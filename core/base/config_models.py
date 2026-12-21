from __future__ import annotations

import logging
import os
from typing import Any, Self
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

logger = logging.getLogger(__name__)


def _parse_bool(val: Any) -> bool:
    if isinstance(val, str):
        return val.lower() in ("true", "1", "t", "yes", "y")
    return bool(val)


class BaseConfigModel(BaseModel):
    """Base model for all configuration sections, providing type coercion,

    dict-like access, serialization, and backward-compatible helper methods.
    """

    model_config = ConfigDict(
        extra="allow",
        populate_by_name=True,
        arbitrary_types_allowed=True,
        validate_assignment=True,
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_none_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            new_data = dict(data)
            for k, v in list(new_data.items()):
                if v is None and k in cls.model_fields:
                    finfo = cls.model_fields[k]
                    # If field expects a model or dict and is passed None, coerce to default/{}
                    factory = finfo.default_factory
                    if callable(factory):
                        try:
                            new_data[k] = factory()  # type: ignore[call-arg]
                        except TypeError:
                            new_data[k] = {}
                    elif isinstance(finfo.default, (BaseModel, dict)):
                        new_data[k] = {}
            return new_data
        return data

    @classmethod
    def _field_name(cls, key: str) -> str:
        """Field name for ``key``, which may be a field name or a field alias (e.g. 'pass' -> 'pass_')."""
        if key not in cls.model_fields:
            for fname, f_info in cls.model_fields.items():
                if f_info.alias == key:
                    return fname
        return key

    def update_from_dict(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        for key, val in data.items():
            if val is None:
                continue
            field_name = self._field_name(key)

            if field_name in self.__class__.model_fields:
                current = getattr(self, field_name, None)
                if isinstance(current, BaseConfigModel) and isinstance(val, dict):
                    current.update_from_dict(val)
                else:
                    try:
                        setattr(self, field_name, val)
                    except Exception:
                        pass
            else:
                setattr(self, key, val)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Self:
        if not isinstance(data, dict):
            return cls()
        return cls.model_validate(data)

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(by_alias=False, mode="python")

    def __getitem__(self, key: str) -> Any:
        try:
            return getattr(self, self._field_name(key))
        except AttributeError:
            raise KeyError(key)

    def __setitem__(self, key: str, value: Any) -> None:
        setattr(self, self._field_name(key), value)

    def __contains__(self, key: object) -> bool:
        return hasattr(self, self._field_name(str(key)))

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, self._field_name(key), default)


# Backward compatibility alias
BaseConfigSection = BaseConfigModel


# ============================================================================
# Section Models
# ============================================================================


class GeneralSettings(BaseConfigModel):
    """General system settings governing database engines, download handling,

    worker loops, rate limits, and archive lifecycle behavior.
    """

    db_engine: str = Field(
        default="postgresql",
        description="Database backend engine. Supported option: 'postgresql'. MySQL and SQLite are unsupported.",
    )
    filename_filter: list[str] = Field(
        default_factory=lambda: ["*.zip"],
        description="File glob patterns used when scanning directories for new archives. Allows accepting alternate extensions such as '*.cbz'.",
    )
    django_secret_key: str = Field(
        default="",
        description=(
            "Django secret key used for session signing and cryptographic tokens. If empty (or set to a publicly "
            "known old default), a random key is generated and persisted to '.django_secret_key' in the config dir."
        ),
    )
    django_debug_mode: bool = Field(
        default=False,
        description="Enable verbose Django debug mode with interactive stack traces. Must be false in production.",
    )
    download_handler: str = Field(
        default="local",
        description="Handler for completed downloads: 'local' (same server), 'remote' (fetch via FTPS or SFTP from remote seedbox, see ftps.protocol), 'local_copy', 'local_move', or 'local_hardlink'.",
    )
    download_handler_torrent: str = Field(
        default="",
        description="Specific download handler override for torrents. If blank, falls back to general.download_handler.",
    )
    download_handler_hath: str = Field(
        default="",
        description="Specific download handler override for H@H downloads. If blank, falls back to general.download_handler.",
    )
    download_ftp_torrent: str = Field(
        default="default",
        description="Connection config key from ftp_configs (FTPS or SFTP) to use for downloading completed torrents.",
    )
    download_ftp_hath: str = Field(
        default="default",
        description="Connection config key from ftp_configs (FTPS or SFTP) to use for downloading completed H@H archives.",
    )
    temp_directory_path: str | None = Field(
        default=None,
        description="Custom filesystem directory for temporary extraction and download staging. If null, the system temp directory is used.",
    )
    wait_timer: float = Field(
        default=6.0,
        description="Politeness delay (in seconds) between outbound HTTP requests to avoid rate limits and IP bans (default: 6.0).",
    )
    timeout_timer: int = Field(
        default=25,
        description="HTTP request timeout (in seconds) for outgoing provider web requests.",
    )
    parallel_post_downloaders: int = Field(
        default=4,
        description=(
            "Maximum number of torrent/H@H downloads transferred into media storage at the same time by the "
            "download progress checker (each remote transfer opens its own FTP/FTPS connection)."
        ),
    )
    parallel_archive_downloaders: int = Field(
        default=1,
        description="Maximum concurrent HTTP archive downloads across providers (0 for synchronous inline downloads, 1+ for background queue).",
    )
    queue_archive_downloads: bool = Field(
        default=True,
        description="Enable queuing of archive HTTP downloads through the background archive download queue.",
    )
    archive_download_queue_startup: bool = Field(
        default=True,
        description="Start the archive download queue scheduler on worker startup.",
    )
    archive_download_queue_cycle_timer: float = Field(
        default=2.0,
        description="Loop interval (in seconds) for the background archive download queue scheduler.",
    )
    archive_download_stall_timeout: float = Field(
        default=180.0,
        description="Stall/inactivity timeout (in seconds) for queued HTTP archive downloads. Downloads making steady progress continue indefinitely, whereas stalled downloads with no progress for this duration are aborted and retried/failed (0 disables).",
    )
    worker_task_stall_timeout: float = Field(
        default=1800.0,
        description="Stall/inactivity timeout (in seconds) for background TaskQueue jobs in WorkerRunner. Tasks making no progress for this duration are terminated and marked as FAILED (0 disables).",
    )
    download_progress_checker_startup: bool = Field(
        default=True,
        description="Start the download progress checker scheduler on worker startup.",
    )
    download_progress_checker_cycle_timer: float = Field(
        default=10.0,
        description="Polling interval (in seconds) for querying torrent client and H@H download progress.",
    )
    stop_on_seen_links: bool = Field(
        default=False,
        description="Global default to stop processing when encountering a link seen before.",
    )
    banned_tags: list[str] = Field(
        default_factory=list,
        alias="discard_tags",
        description="Deprecated: the ban filters are set on the Ban filters page (/ban-filters/) and kept in the "
        "database. Only read once, by the migration that imports them.",
    )
    banned_uploaders: list[str] = Field(
        default_factory=list,
        description="Deprecated: see banned_tags. Only read once, by the migration that imports them.",
    )
    banned_search_queries: list[str] = Field(
        default_factory=list,
        description="Deprecated: see banned_tags. Only read once, by the migration that imports them.",
    )
    ignore_global_filters: bool = Field(
        default=False,
        description="Ignore the global ban filters (Ban filters page) when crawling.",
    )
    add_as_public: bool = Field(
        default=False,
        description="Automatically mark all newly discovered or downloaded galleries as public (visible to anonymous guests).",
    )
    mark_similar_new_archives: bool = Field(
        default=False,
        description="Automatically generate review marks in the Mark system when a newly added archive is similar to an existing one.",
    )
    viewer_read_from_zip: bool = Field(
        default=False,
        description="Let logged-in users read archives that aren't extracted in the image viewer (/new-image-viewer/): each page is read from the zip when it's requested, so nothing has to be extracted first. The image viewer and the API it uses need a login.",
    )
    flatten_nested_zips: bool = Field(
        default=True,
        description="When adding an archive, replace the zip/cbz files nested inside it with folders, so its pages can be read directly. The file is only rewritten if every page comes out identical and in the same order.",
    )
    process_pool_workers: int = Field(
        default=0,
        description="Number of worker processes in the process pool for CPU-bound tasks (pHash, resizing, zip CRC). 0 auto-selects half of CPU cores.",
    )
    auto_match_phash_tags_archives: bool = Field(
        default=False,
        description="Automatically correlate perceptual hash tags across similar archives in the database.",
    )
    reciprocal_similarity_marks: bool = Field(
        default=False,
        description=(
            "When an archive's similarity marks list another archive, also add it to the other archive's mark of "
            "the same kind, and remove it when it's no longer found. Binned archives don't get new marks."
        ),
    )
    default_wanted_publisher: str = Field(
        default="",
        description="Default publisher value applied when creating new wanted galleries.",
    )
    default_wanted_categories: list[str] = Field(
        default_factory=lambda: ["Doujinshi", "Artist CG"],
        description="Default categories selected for wanted gallery searches.",
    )
    default_wanted_providers: list[str] = Field(
        default_factory=lambda: ["panda"],
        description="Default upstream providers queried for wanted gallery searches.",
    )
    recheck_wanted_on_update: bool = Field(
        default=False,
        description="Create review marks when metadata updates invalidate a previously matched WantedGallery.",
    )
    vertical_image_max_width: int = Field(
        default=900,
        description="Maximum width (in pixels) for vertical portrait pages during reduced/resized extraction.",
    )
    horizontal_image_max_width: int = Field(
        default=1500,
        description="Maximum width (in pixels) for horizontal landscape pages during reduced/resized extraction.",
    )
    force_log_level: str = Field(
        default="INFO",
        description="Minimum logging level output to rotating log files ('DEBUG', 'INFO', 'WARNING', 'ERROR').",
    )
    sql_log_level: str = Field(
        default="INFO",
        description="Minimum logging level written to the database ServerLog table ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL').",
    )
    disable_sql_log: bool = Field(
        default=False,
        description="Disable writing application logs to the database ServerLog table.",
    )
    sql_log_batch_size: int = Field(
        default=50,
        ge=1,
        description="Number of buffered log records that triggers an immediate batched database insert.",
    )
    sql_log_flush_interval_ms: int = Field(
        default=250,
        ge=10,
        description="Maximum interval in milliseconds before flushing buffered log records to the database.",
    )
    sql_log_max_queue_size: int = Field(
        default=5000,
        ge=10,
        description="Maximum number of log records buffered in memory before dropping excess entries.",
    )
    sql_log_synchronous_commit: bool = Field(
        default=False,
        description="When false (default), log batch inserts use PostgreSQL SET LOCAL synchronous_commit = off to reduce WAL fsync overhead.",
    )
    max_torrent_lifespan: int = Field(
        default=0,
        description="Maximum time before completed torrents are removed from the torrent client (0 keeps torrents indefinitely).",
    )
    max_torrent_lifespan_type: str = Field(
        default="days",
        description="Time unit for max_torrent_lifespan ('minutes', 'hours', 'days', 'weeks').",
    )
    non_current_links_as_deleted: bool = Field(
        default=False,
        description="When crawling revision chains, treat non-latest/superseded gallery links as deleted.",
    )
    recycle_failed_checks_downloads: bool = Field(
        default=False,
        description="Automatically move downloaded archives failing integrity or checksum checks to the recycle bin.",
    )
    requeue_failed_downloads: bool = Field(
        default=True,
        description="Automatically re-enqueue failed downloads (e.g. corrupt zip, size mismatch) with an alternate downloader.",
    )
    failed_download_downloader: str = Field(
        default="panda_archive",
        description="Downloader or custom downloader to invoke when requeueing a failed download.",
    )


class AllowedSettings(BaseConfigModel):
    """User permissions and operational toggles controlling metadata overwrites,

    redownloads, and archive conversions.
    """

    replace_metadata: bool = Field(
        default=False,
        description="Allow overwriting existing gallery metadata with upstream data when processing an already added gallery.",
    )
    redownload: bool = Field(
        default=False,
        description="Allow redownloading archives that have already been downloaded previously. Caution: link monitors will repeatedly re-fetch files if enabled.",
    )
    auto_download_nested: bool = Field(
        default=False,
        description="For providers supporting gallery relationships, automatically fetch and download child/parent galleries.",
    )
    retry_failed: bool = Field(
        default=False,
        description="Allow retrying downloads for galleries previously marked with a failed download status.",
    )
    internal_matches_for_non_matches: bool = Field(
        default=False,
        description="After finding a non-match upstream, attempt matching against local database archives immediately.",
    )
    convert_others_to_zip: bool = Field(
        default=True,
        description="Automatically convert downloaded RAR (.rar) and 7-Zip (.7z) archives into standard ZIP files.",
    )
    non_current_links_as_deleted: bool = Field(
        default=False,
        description="Add links not considered the last of their chain as deleted.",
    )
    requeue_failed_downloads: bool = Field(
        default=True,
        alias="requeue_failed",
        description="Requeue failed downloads with a fallback downloader.",
    )
    failed_download_downloader: str = Field(
        default="panda_archive",
        alias="requeue_downloader",
        description="Downloader to use when requeueing a failed download.",
    )


class MonitoredLinksSettings(BaseConfigModel):
    """Controls the background threads for monitored links polling."""

    enable: bool = Field(
        default=False,
        description="Enable the monitored links background subsystem to periodically check subscribed URLs.",
    )


class BacklogSearchUrlItem(BaseConfigModel):
    name: str = Field(default="", description="Identifier name for the backlog search feed.")
    url: str = Field(default="", description="Target search URL to crawl for backlog archives.")


DEFAULT_BACKLOG_SEARCH_URLS: list[dict[str, str]] = [
    {
        "name": "panda_backlog",
        "url": "https://e-hentai.org/?f_doujinshi=1&f_manga=1&f_artistcg=1&f_gamecg=1&f_western=0&f_non-h=1"
        "&f_imageset=1&f_cosplay=0&f_asianporn=0&f_misc=0&f_apply=Apply+Filter&f_search=",
    },
    {
        "name": "chaika_backlog",
        "url": "https://panda.chaika.moe/meta/es-gallery-json/?sort=posted_date&order=desc&q=",
    },
]


class BacklogSearchSettings(BaseConfigModel):
    """Backlog search: looking for a wanted gallery or a release series issue in provider searches."""

    enable: bool = Field(
        default=False,
        description="Unused.",
    )
    urls: list[BacklogSearchUrlItem] | list[dict[str, str]] = Field(
        default_factory=lambda: [dict(item) for item in DEFAULT_BACKLOG_SEARCH_URLS],
        description="Deprecated: the backlog sources are set on the Backlog sources page (/backlog-sources/) and kept "
        "in the database. Only read once, by the migration that imports them (the default, when not set).",
    )
    non_current_links_as_deleted: bool | None = Field(
        default=None,
        description="Default for the 'Add non-current galleries as deleted' option of a wanted gallery's backlog search "
        "(can be changed on each run). If null, falls back to the global non_current_links_as_deleted.",
    )


class AutoWantedSettings(BaseConfigModel):
    """Automatic wanted gallery generator based on provider scraping and filters."""

    enable: bool = Field(
        default=True,
        description="Enable automatic wanted gallery generator.",
    )
    startup: bool = Field(
        default=False,
        description="Start the auto-wanted scheduler upon worker runner startup.",
    )
    cycle_timer: float = Field(
        default=4.0,
        description="How often (in hours) the auto wanted sources without their own frequency run.",
    )
    providers: list[str] = Field(
        default_factory=list,
        description="Deprecated: the active auto wanted sources (/auto-wanted/) run. Only used when importing the old "
        "provider attribute queries, which are active when their provider is listed here.",
    )
    unwanted_title: str = Field(
        default="[Chinese]",
        description="Default unwanted title of new auto wanted sources, added to the wanted galleries they create.",
    )
    regexp_unwanted_title: bool = Field(
        default=False,
        description="Treat unwanted_title as a regular expression pattern.",
    )
    regexp_unwanted_title_icase: bool = Field(
        default=False,
        description="Enable case-insensitive matching for the unwanted_title regex.",
    )


class AutoUpdaterSettings(BaseConfigModel):
    """Automatic background updater for refreshing gallery tags, ratings, and metadata."""

    enable: bool = Field(
        default=False,
        description="Enable the auto updater scheduler, which runs the active schedules set up on /auto-updater/.",
    )
    startup: bool = Field(
        default=False,
        description="Start the auto-updater worker upon worker runner launch.",
    )
    cycle_timer: float = Field(
        default=2.0,
        description="Deprecated, only used to import the old configuration as schedules: days between the old "
        "updater's runs.",
    )
    buffer_back: int = Field(
        default=8,
        description="Deprecated, only used to import the old configuration as schedules: the old updater updated the "
        "galleries posted up to cycle_timer + buffer_back days ago.",
    )
    buffer_after: int = Field(
        default=0,
        description="Deprecated, only used to import the old configuration as schedules: and at least buffer_after "
        "days ago.",
    )
    providers: list[str] = Field(
        default_factory=lambda: ["panda"],
        description="Deprecated, only used to import the old configuration: the providers that were updated.",
    )


class PushoverSettings(BaseConfigModel):
    """Deprecated: the old global Pushover setup. Notifications are now set up per user (Profile > Notifications).

    Only read by the migration that imports it as a Pushover channel of the first superuser.
    """

    enable: bool = Field(
        default=False,
        description="Deprecated, only used to import the old configuration: enable Pushover notifications.",
    )
    user_key: str = Field(
        default="",
        description="Deprecated, only used to import the old configuration: Pushover user or group key.",
    )
    token: str = Field(
        default="",
        description="Deprecated, only used to import the old configuration: Pushover application API token.",
    )
    device: str = Field(
        default="",
        description="Deprecated, only used to import the old configuration: device to receive notifications.",
    )
    sound: str = Field(
        default="",
        description="Deprecated, only used to import the old configuration: notification sound.",
    )


class NotificationSettings(BaseConfigModel):
    """Delivery of the notifications users set up on their profile (Pushover, webhooks, email)."""

    enable: bool = Field(
        default=True,
        description=(
            "Enable notifications. When disabled, no notification is queued and the dispatcher scheduler doesn't "
            "start. Users set up what they receive, and where, on their profile."
        ),
    )
    dispatch_interval_seconds: float = Field(
        default=15.0,
        gt=0,
        description="Seconds between runs of the dispatcher that sends the queued notifications.",
    )
    request_timeout: float = Field(
        default=15.0,
        gt=0,
        description="Timeout in seconds for each request to a notification service (Pushover, webhooks).",
    )
    max_attempts: int = Field(
        default=5,
        ge=1,
        description="Attempts to send a notification before it's marked as failed. Retries back off exponentially.",
    )
    wait_for_archive_hours: float = Field(
        default=168.0,
        gt=0,
        description=(
            "Hours a notification about an archive waits for the archive download to finish (torrents, queued "
            "downloads, transfers). After that it's cancelled."
        ),
    )
    history_days: int = Field(
        default=30,
        ge=1,
        description="Days the sent, failed and cancelled notifications are kept, to be shown on the profile.",
    )
    operational_cooldown_minutes: float = Field(
        default=60.0,
        ge=0,
        description=(
            "Operational notifications (failed tasks, provider bans, scheduler errors, new submissions) about the "
            "same thing are sent to a channel at most once per this many minutes. What happens in between is sent "
            "together at the end. 0: no cooldown."
        ),
    )
    pushover_app_token: str = Field(
        default="",
        description=(
            "Pushover application API token used by the Pushover channels that don't set their own. Lets users set "
            "up a channel with just their user key."
        ),
    )
    webhook_block_private_addresses: bool = Field(
        default=False,
        description=(
            "Don't let webhook channels reach loopback, private, link-local (cloud metadata such as "
            "169.254.169.254), shared (CGNAT), multicast or other non-public addresses, except the hosts in "
            "webhook_allowed_hosts. For instances where users that aren't the operator can create webhooks."
        ),
    )
    webhook_allowed_hosts: list[str] = Field(
        default_factory=list,
        description=(
            "Hosts webhooks may reach even when webhook_block_private_addresses is on: a host name "
            "(homeassistant.lan), every subdomain of a domain (*.example.lan), an IP address or a CIDR network "
            "(192.168.1.0/24)."
        ),
    )

    @field_validator("webhook_allowed_hosts")
    @classmethod
    def validate_webhook_allowed_hosts(cls, value: list[str]) -> list[str]:
        import ipaddress

        entries = [entry.strip() for entry in value if entry and entry.strip()]
        for entry in entries:
            # Same rule as viewer.notifications.webhook_guard.parse_network: what looks like an address must be one.
            if "/" in entry or entry.replace(".", "").isdigit():
                try:
                    ipaddress.ip_network(entry.strip("[]"), strict=False)
                except ValueError:
                    raise ValueError("Invalid IP address or network in webhook_allowed_hosts: {}".format(entry))
        return entries


class GalleryDLSettings(BaseConfigModel):
    """Configuration for external gallery-dl downloader integration."""

    executable_name: str = Field(
        default="gallery-dl",
        description="gallery-dl executable name.",
    )
    executable_path: str = Field(
        default="",
        description="Custom absolute path to gallery-dl binary. If blank, resolved from system PATH.",
    )
    config_file: str = Field(
        default="",
        description="Optional custom configuration file path passed to gallery-dl.",
    )
    extra_arguments: str = Field(
        default="",
        description="Additional command-line arguments passed to gallery-dl invocations.",
    )


class CloningImageToolSettings(BaseConfigModel):
    """External image processing tool applied during archive cloning and modification."""

    enable: bool = Field(
        default=False,
        description="Enable external image post-processing tool during archive cloning.",
    )
    name: str = Field(
        default="",
        description="Display name for the image tool.",
    )
    executable_path: str = Field(
        default="",
        description="Executable command path. Use '{input}' and '{output}' kwargs for runtime replacements.",
    )
    description: str = Field(
        default="",
        description="Human-readable description of the tool.",
    )
    file_filters: list[str] = Field(
        default_factory=lambda: ["*.png"],
        description="File glob patterns to process with the tool (e.g. ['*.png', '*.jpg']).",
    )
    extra_arguments: list[str] | str = Field(
        default_factory=list,
        description="Additional CLI arguments passed to the executable.",
    )


class ArchiveAnalysisToolConfig(BaseConfigModel):
    """External command-line analyzer invoked per archive by /archive-analysis/."""

    enable: bool = Field(
        default=True,
        description="Enable this archive analysis tool.",
    )
    name: str = Field(
        default="",
        description="Display name shown in the UI (defaults to the tool key if omitted).",
    )
    description: str = Field(
        default="",
        description="Human-readable description of what this analyzer detects.",
    )
    executable_path: str = Field(
        default="",
        description=(
            "Command template executed without a shell. Supports '{archive}', '{archive_id}', and '{title}' "
            "placeholders (if '{archive}' is omitted, the archive file path is appended as the final argument). "
            "Must print a JSON verdict object to stdout."
        ),
    )
    extra_arguments: list[str] | str = Field(
        default_factory=list,
        description="Optional extra CLI arguments appended to the command.",
    )
    timeout: int = Field(
        default=120,
        ge=5,
        description="Per-archive subprocess timeout in seconds.",
    )
    default_mark_reason: str = Field(
        default="bloated_archive",
        description="Default ArchiveManageEntry mark_reason used when writing system marks if the tool omits one.",
    )
    default_priority: float = Field(
        default=2.0,
        description="Default mark priority (0-5) used if the tool omits severity/priority.",
    )
    clear_mark_on_pass: bool = Field(
        default=False,
        description="When writing marks during a run, clear any existing system mark with default_mark_reason if an archive passes.",
    )

    def get_label(self, fallback_key: str = "") -> str:
        if self.name and self.name.strip():
            return self.name.strip()
        return fallback_key or "analyzer"


class ArchiveAnalysisSettings(BaseConfigModel):
    """Configuration for external archive quality / bloat / upscale analysis tools."""

    enable: bool = Field(
        default=False,
        description="Enable the /archive-analysis/ external analyzer integration.",
    )
    default_tool: str = Field(
        default="",
        description="Key of the default analysis tool selected in the UI.",
    )
    tools: dict[str, ArchiveAnalysisToolConfig] = Field(
        default_factory=dict,
        description="Named external archive analysis tools (key -> ArchiveAnalysisToolConfig).",
    )
    parallel_archives: int = Field(
        default=4,
        ge=1,
        description=(
            "Archives an analysis run checks at the same time, each with its own analyzer process "
            "(the bundled analyzer uses one core and a few hundred MB each)."
        ),
    )

    def enabled_tools(self) -> dict[str, ArchiveAnalysisToolConfig]:
        if not self.enable:
            return {}
        return {
            key: tool
            for key, tool in self.tools.items()
            if tool.enable and bool((tool.executable_path or "").strip())
        }

    def get_tool(self, key: str) -> ArchiveAnalysisToolConfig | None:
        return self.enabled_tools().get(key)

    def resolve_default_tool_key(self) -> str:
        enabled = self.enabled_tools()
        if not enabled:
            return ""
        if self.default_tool and self.default_tool in enabled:
            return self.default_tool
        return next(iter(enabled))


class ArchiveRecreationToolConfig(BaseConfigModel):
    """External command-line tool that writes an optimized copy of an archive (see docs/ARCHIVE_ANALYSIS.md)."""

    enable: bool = Field(
        default=True,
        description="Enable this archive recreation tool.",
    )
    name: str = Field(
        default="",
        description="Display name shown in the UI (defaults to the tool key if omitted).",
    )
    description: str = Field(
        default="",
        description="Human-readable description of what this tool does.",
    )
    executable_path: str = Field(
        default="",
        description=(
            "Command template executed without a shell. Placeholders: '{input_archive}', '{output_archive}', "
            "'{analysis_json}' (a JSON file with the analysis verdict), '{action}', '{archive_id}' and '{title}'. "
            "The tool writes the new zip to '{output_archive}'; page file extensions may change (PNG -> WebP)."
        ),
    )
    extra_arguments: list[str] | str = Field(
        default_factory=list,
        description="Optional extra CLI arguments appended to the command.",
    )
    timeout: int = Field(
        default=1800,
        ge=10,
        description="Per-archive subprocess timeout in seconds.",
    )
    actions: list[str] = Field(
        default_factory=list,
        description=(
            "recommended_action tokens this tool handles (e.g. ['convert_png_l', 'convert_webp']). "
            "Empty means every action."
        ),
    )

    def get_label(self, fallback_key: str = "") -> str:
        if self.name and self.name.strip():
            return self.name.strip()
        return fallback_key or "recreator"

    def handles(self, action: str) -> bool:
        return not self.actions or action in self.actions


class IngestOptimizationSettings(BaseConfigModel):
    """Analyze new archives when they are ingested and optimize their file in place (no new archive)."""

    enable: bool = Field(
        default=False,
        description=(
            "Analyze every new archive (uploads, finished downloads, folder crawls) and, when the analyzer recommends "
            "one of 'actions', replace its file with the optimized copy. The original file is deleted."
        ),
    )
    analysis_tool: str = Field(
        default="",
        description="Key of the archive_analysis tool to run (defaults to archive_analysis.default_tool).",
    )
    recreation_tool: str = Field(
        default="",
        description="Key of the archive_recreation tool to run (defaults to archive_recreation.default_tool).",
    )
    actions: list[str] = Field(
        default_factory=lambda: ["convert_png_l", "optimize_png"],
        description="recommended_action tokens applied automatically. Other findings are only recorded.",
    )
    allow_lossy: bool = Field(
        default=False,
        description="Accept an optimized file whose pages aren't pixel identical to the original's.",
    )
    sources: list[str] = Field(
        default_factory=lambda: ["upload", "download", "folder"],
        description="Where the new archives come from: 'upload', 'download' and/or 'folder' (folder crawler).",
    )
    delay_seconds: int = Field(
        default=60,
        ge=0,
        description="Wait before optimizing, so the checks that run after a download finishes are done.",
    )
    write_marks: bool = Field(
        default=False,
        description="Write a system mark for archives flagged by the analyzer that weren't optimized.",
    )


class ArchiveRecreationSettings(BaseConfigModel):
    """External archive recreation / optimization tools driven by /archive-analysis/ results."""

    enable: bool = Field(
        default=False,
        description="Enable archive recreation from /archive-analysis/ results and the archive manager.",
    )
    default_tool: str = Field(
        default="",
        description="Key of the default recreation tool.",
    )
    tools: dict[str, ArchiveRecreationToolConfig] = Field(
        default_factory=dict,
        description="Named external archive recreation tools (key -> ArchiveRecreationToolConfig).",
    )
    max_phash_distance: int = Field(
        default=6,
        ge=0,
        le=64,
        description="Largest pHash distance between an original page and its re-encoded page.",
    )
    min_psnr: float = Field(
        default=30.0,
        ge=0.0,
        description=(
            "A re-encoded page whose pHash distance is too large still passes with at least this PSNR (dB) "
            "against the original (pHash is unstable on pages with little structure)."
        ),
    )
    min_savings_pct: float = Field(
        default=5.0,
        ge=0.0,
        description="Discard the new file unless it is at least this much smaller (percent of the original).",
    )
    review_by_default: bool = Field(
        default=True,
        description=(
            "Recreated archives start as a private copy for review (the original stays) instead of replacing the "
            "original right away."
        ),
    )
    ingest: IngestOptimizationSettings = Field(
        default_factory=IngestOptimizationSettings,
        description="Analyze and optimize new archives when they are ingested.",
    )

    def enabled_tools(self) -> dict[str, ArchiveRecreationToolConfig]:
        if not self.enable:
            return {}
        return {
            key: tool
            for key, tool in self.tools.items()
            if tool.enable and bool((tool.executable_path or "").strip())
        }

    def get_tool(self, key: str) -> ArchiveRecreationToolConfig | None:
        return self.enabled_tools().get(key)

    def resolve_default_tool_key(self) -> str:
        enabled = self.enabled_tools()
        if not enabled:
            return ""
        if self.default_tool and self.default_tool in enabled:
            return self.default_tool
        return next(iter(enabled))

    def tool_for_action(self, action: str, preferred: str = "") -> tuple[str, ArchiveRecreationToolConfig] | None:
        """The tool to run for ``action``: ``preferred`` (or the default tool) when it handles it, else the first
        one that does."""
        enabled = self.enabled_tools()
        for key in (preferred, self.resolve_default_tool_key()):
            if key and key in enabled and enabled[key].handles(action):
                return key, enabled[key]
        for key, tool in enabled.items():
            if tool.handles(action):
                return key, tool
        return None


class MailSettings(BaseConfigModel):
    """SMTP email notifications for server errors and gallery submissions."""

    enable: bool = Field(
        default=False,
        description="Enable email error reporting and submission notifications.",
    )
    mailhost: str = Field(
        default="",
        description="SMTP mail server host (e.g. 'smtp.example.com' or 'smtp.example.com:587').",
    )
    from_: str = Field(
        default="",
        alias="from",
        description="Sender email address for outgoing alerts.",
    )
    to: str = Field(
        default="",
        description="Destination email address for system alerts.",
    )
    credentials: tuple[str, str] | None = Field(
        default=None,
        description="Tuple of (username, password) for SMTP auth.",
    )
    username: str = Field(
        default="",
        description="SMTP username for authentication.",
    )
    password: str = Field(
        default="",
        description="SMTP password for authentication.",
    )
    subject: str = Field(
        default="Panda Backup Error",
        description="Subject line for error notification emails.",
    )

    @model_validator(mode="after")
    def _compute_credentials(self) -> Self:
        if self.username and self.password and self.credentials is None:
            self.credentials = (self.username, self.password)
        return self

    def update_from_dict(self, data: dict[str, Any]) -> None:
        super().update_from_dict(data)
        if "from" in data:
            self.from_ = str(data["from"])
        if "username" in data and "password" in data:
            self.credentials = (str(data["username"]), str(data["password"]))
            self.username = str(data["username"])
            self.password = str(data["password"])


class ElasticSearchSettings(BaseConfigModel):
    """Elasticsearch 8.x configuration for full-text search, autocomplete, and match deduplication."""

    enable: bool = Field(
        default=False,
        description="Enable Elasticsearch for advanced search and faceted navigation.",
    )
    enable_match: bool = Field(
        default=False,
        description="Enable dedicated Elasticsearch matching index for fast title and hash similarity lookups.",
    )
    url: str = Field(
        default="http://localhost:9200/",
        description="Elasticsearch base connection URL.",
    )
    max_result_window: int = Field(
        default=10000,
        description="Maximum search result window limit for pagination (index.max_result_window).",
    )
    auto_refresh: bool = Field(
        default=False,
        description="Force index refresh immediately after indexing archives (leave false in production).",
    )
    auto_refresh_gallery: bool = Field(
        default=False,
        description="Force index refresh immediately after indexing upstream galleries.",
    )
    index_name: str = Field(
        default="viewer",
        description="Elasticsearch index name for local archives.",
    )
    gallery_index_name: str = Field(
        default="viewer_gallery",
        description="Elasticsearch index name for upstream gallery metadata.",
    )
    match_index_name: str = Field(
        default="viewer_match",
        description="Elasticsearch index name used for fast title and tag matching.",
    )
    only_index_public: bool = Field(
        default=False,
        description="Only index public archives and galleries. Not needed to hide private items: the search pages, "
        "the Explorer and the search API only show public items to anonymous users. Only turn it on when something "
        "else reads the index directly.",
    )
    enable_content: bool = Field(
        default=False,
        description="Enable the content index (page transcripts, speech bubbles and contextual metrics from manga-extractor) and the Content Search page.",
    )
    content_index_name: str = Field(
        default="viewer_content",
        description="Elasticsearch index name for archive and page contents (manga-extractor data).",
    )
    timeout: int = Field(
        default=20,
        description="Elasticsearch request timeout in seconds.",
    )
    number_of_replicas: int | None = Field(
        default=None,
        ge=0,
        description="Optional index.number_of_replicas set when creating/recreating indices (use 0 on single-node clusters to keep cluster status green).",
    )


class WebServerSettings(BaseConfigModel):
    """Web server configuration for WSGI hosting (Gunicorn on Unix, Waitress on Windows)."""

    backend: str = Field(
        default="gunicorn",
        description="Webserver backend to use: 'gunicorn' (default on Unix, recommended for production) or 'waitress' (Windows fallback).",
    )
    bind_address: str = Field(
        default="0.0.0.0",
        description="IP address to bind the web server to ('127.0.0.1' for local proxy, '0.0.0.0' for public access).",
    )
    bind_port: int = Field(
        default=8090,
        description="TCP port to listen on.",
    )
    socket_file: str | None = Field(
        default=None,
        description="UNIX domain socket file path to bind to (e.g. '/tmp/panda.sock') instead of a TCP port.",
    )
    enable_ssl: bool = Field(
        default=False,
        description="Enable HTTPS/SSL on the web server directly (Gunicorn only).",
    )
    ssl_certificate: str = Field(
        default="/home/panda/certs/panda.crt",
        description="Path to SSL certificate file (required if enable_ssl is true).",
    )
    ssl_private_key: str = Field(
        default="/home/panda/certs/panda.key",
        description="Path to SSL private key file (required if enable_ssl is true).",
    )
    write_access_log: bool = Field(
        default=False,
        description="Write HTTP access log to file.",
    )
    log_to_screen: bool = Field(
        default=False,
        description="Print web server logs to console screen / stdout.",
    )
    auto_reload: bool = Field(
        default=False,
        description="Automatically reload the web server when Python source files change (Gunicorn only; for development).",
    )
    socket_queue_size: int = Field(
        default=5,
        description="TCP listen backlog size for incoming connection queues.",
    )
    workers: int = Field(
        default=4,
        description="Number of worker processes (Gunicorn only).",
    )
    threads: int = Field(
        default=1,
        description="Number of threads per worker process (Gunicorn) or worker thread count (Waitress, defaults to 4 when left at 1).",
    )
    timeout: int = Field(
        default=60,
        description="Worker/channel timeout in seconds before restarting unresponsive workers or closing idle channels.",
    )
    keepalive: int = Field(
        default=65,
        ge=0,
        description="HTTP keep-alive timeout in seconds (Gunicorn only). Default 65 matches Nginx keepalive_timeout to avoid upstream Broken pipe / Connection reset errors.",
    )

    def update_from_dict(self, data: dict[str, Any]) -> None:
        super().update_from_dict(data)
        backend = data.get("backend") or data.get("engine") or data.get("type")
        if backend:
            self.backend = str(backend).lower()


class UrlSettings(BaseConfigModel):
    """URL routing, reverse proxy headers, CORS, and public access endpoints."""

    media_url: str = Field(
        default="/media/",
        description="Base URL path for serving user media and archives.",
    )
    static_url: str = Field(
        default="/static/",
        description="Base URL path for serving static CSS and JavaScript assets.",
    )
    viewer_main_url: str = Field(
        default="",
        description="Optional custom URL prefix for viewer routes.",
    )
    behind_proxy: bool = Field(
        default=False,
        description=(
            "Set to true if served behind a reverse proxy (Nginx, Traefik, Caddy) to fix absolute URL generation "
            "and enable X-Accel-Redirect file/image serving."
        ),
    )
    enable_public_submit: bool = Field(
        default=False,
        description="Enable the public /submit endpoint for unregistered visitors to suggest URLs.",
    )
    enable_public_stats: bool = Field(
        default=False,
        description="Enable public access to repository statistics dashboards.",
    )
    enable_public_marks: bool = Field(
        default=False,
        description="Enable public display of similarity marks on archive detail pages.",
    )
    public_mark_reasons: list[str] = Field(
        default_factory=lambda: ["images_sha1_similarity", "images_phash_similarity"],
        description="List of mark reason identifiers visible to public viewers when enable_public_marks is true.",
    )
    external_media_server: str = Field(
        default="",
        description="Base URL of an external CDN or media server used for offloading archive downloads.",
    )
    external_as_main_download: bool = Field(
        default=False,
        description="Direct primary download links to the external media server instead of the local web server.",
    )
    main_webserver_url: str = Field(
        default="",
        description="Canonical public-facing URL (scheme + domain) used to resolve absolute links in background tasks.",
    )
    site_name: str = Field(
        default="",
        description=(
            "Name of this site, shown in notifications and admin report emails to tell instances apart. "
            "Empty: the host of main_webserver_url."
        ),
    )
    elasticsearch_as_main_urls: bool = Field(
        default=False,
        description="Route standard search URLs directly through Elasticsearch endpoints.",
    )
    elasticsearch_archive_url: str = Field(
        default="es-index",
        description="View name or URL path for Elasticsearch archive queries.",
    )
    elasticsearch_gallery_url: str = Field(
        default="es-gallery-index",
        description="View name or URL path for Elasticsearch gallery queries.",
    )
    cors_allowed_origins: list[str] = Field(
        default_factory=list,
        description="List of origin domains allowed to access APIs via Cross-Origin Resource Sharing (CORS).",
    )
    cors_allow_all_origins: bool = Field(
        default=False,
        description="Allow all origins to access API endpoints (Access-Control-Allow-Origin: *).",
    )

    def site_label(self) -> str:
        """The site's name for messages sent outside it: ``site_name``, or the host of ``main_webserver_url``."""
        if self.site_name.strip():
            return self.site_name.strip()
        return urlsplit(self.main_webserver_url or "").netloc


class MatchParamsSettings(BaseConfigModel):
    """Matching engine parameters and re-matching behavior."""

    rematch_file: bool = Field(
        default=False,
        description="Re-evaluate archives that already have a match entry if their current match type is in rematch_file_list.",
    )
    rematch_file_list: list[str] = Field(
        default_factory=lambda: ["non-match"],
        description="List of match_types eligible for rematching.",
    )
    rehash_files: bool = Field(
        default=False,
        description="Recompute CRC32 checksums for local archives during matching.",
    )
    copy_match_file: bool = Field(
        default=True,
        description="If an archive with the same CRC32 checksum is found, copy its matching metadata directly.",
    )


class LocationsSettings(BaseConfigModel):
    """Filesystem storage paths for media, static assets, downloads, and logs."""

    media_root: str = Field(
        default="",
        description="Absolute filesystem path where media files (archives, thumbnails, extracted pages) are stored.",
    )
    static_root: str = Field(
        default="",
        description="Absolute filesystem path where static assets are collected. If blank, Django defaults to '<BASE_DIR>/static/'.",
    )
    static_overrides_dir: str = Field(
        default="",
        description=(
            "Folder with static files that replace the bundled ones at the same relative path (favicon.ico, "
            "favicon-32.png, css/...), picked up by collectstatic. If blank, '<config_dir>/static_overrides/' "
            "is used when it exists."
        ),
    )
    archive_dl_folder: str = Field(
        default="galleries/archive_dls",
        description="Relative subdirectory under media_root where direct archive HTTP downloads are stored.",
    )
    torrent_dl_folder: str = Field(
        default="galleries/torrent_dls",
        description="Relative subdirectory under media_root where completed torrent downloads are stored.",
    )
    log_location: str = Field(
        default="",
        description="Custom absolute path for application log file. If blank, defaults to '<default_dir>/viewer.log'.",
    )


class DatabaseSettings(BaseConfigModel):
    """Database connection parameters for PostgreSQL backend."""

    postgresql_name: str = Field(default="pandaweb", description="PostgreSQL database name.")
    postgresql_user: str = Field(default="pandaadmin", description="PostgreSQL username.")
    postgresql_password: str = Field(default="pandaadmin", description="PostgreSQL password.")
    postgresql_host: str = Field(default="localhost", description="PostgreSQL host server.")
    postgresql_port: str = Field(default="5432", description="PostgreSQL port.")

    conn_max_age: int | None = Field(
        default=600,
        description="Maximum age in seconds of persistent database connections for web requests (0 to close after each request, null for unlimited).",
    )
    worker_conn_max_age: int | None = Field(
        default=None,
        description="Optional override for database connection max age in seconds for background worker processes. If null, falls back to conn_max_age.",
    )
    conn_health_checks: bool = Field(
        default=True,
        description="Perform a health check (is_usable) before reusing an existing database connection.",
    )
    pooling: bool = Field(
        default=False,
        description="Enable Django 5+ native connection pooling (via psycopg_pool). When true, CONN_MAX_AGE is forced to 0.",
    )
    pool_min_size: int = Field(
        default=4,
        description="Minimum number of database connections maintained in the pool when pooling is enabled.",
    )
    pool_max_size: int | None = Field(
        default=10,
        description="Maximum number of database connections allowed in the pool when pooling is enabled (null for unlimited/backend default).",
    )
    pool_timeout: float = Field(
        default=30.0,
        description="Timeout in seconds waiting for an available connection from the pool before erroring.",
    )
    pool_max_lifetime: float | None = Field(
        default=None,
        description="Maximum lifetime in seconds for a connection in the pool before being retired (null for no limit).",
    )
    pool_max_idle: float | None = Field(
        default=600.0,
        description="Maximum time in seconds an idle connection exceeding pool_min_size can remain in the pool (null for no idle closing).",
    )
    statement_timeout: int | None = Field(
        default=30000,
        description="PostgreSQL statement_timeout in milliseconds for web requests (0 or null to disable).",
    )
    worker_statement_timeout: int | None = Field(
        default=None,
        description="Optional PostgreSQL statement_timeout in milliseconds for background worker processes (0 or null for unlimited).",
    )

    @field_validator("postgresql_port", mode="before")
    @classmethod
    def _coerce_postgresql_port(cls, v: Any) -> str:
        if v is None:
            return "5432"
        return str(v)

    @field_validator("conn_max_age", "worker_conn_max_age", mode="before")
    @classmethod
    def _coerce_conn_max_age(cls, v: Any) -> int | None:
        if v is None or v == "" or str(v).lower() in ("none", "null"):
            return None
        return int(v)

    @field_validator("statement_timeout", "worker_statement_timeout", mode="before")
    @classmethod
    def _coerce_statement_timeout(cls, v: Any) -> int | None:
        if v is None or v == "" or str(v).lower() in ("none", "null"):
            return None
        val = int(v)
        if val < 0:
            raise ValueError("statement_timeout must be non-negative")
        return val

    @field_validator("pool_max_size", mode="before")
    @classmethod
    def _coerce_pool_max_size(cls, v: Any) -> int | None:
        if v is None or v == "" or str(v).lower() in ("none", "null"):
            return None
        return int(v)

    @field_validator("pool_max_lifetime", "pool_max_idle", mode="before")
    @classmethod
    def _coerce_pool_float_or_none(cls, v: Any) -> float | None:
        if v is None or v == "" or str(v).lower() in ("none", "null"):
            return None
        return float(v)


class TorrentSettings(BaseConfigModel):
    """Torrent client RPC connection details (Transmission or qBittorrent)."""

    client: str = Field(
        default="transmission",
        description="Torrent client engine. Supported options: 'transmission' or 'qbittorrent'.",
    )
    user: str = Field(
        default="panda",
        description="Username for torrent client RPC / WebUI authentication.",
    )
    pass_: str = Field(
        default="panda",
        alias="pass",
        description="Password for torrent client RPC / WebUI authentication.",
    )
    address: str = Field(
        default="http://localhost/transmission/rpc",
        description="URL address or host for torrent client RPC / WebUI.",
    )
    port: int = Field(
        default=9091,
        description="Port number for torrent client RPC / WebUI.",
    )
    download_dir: str = Field(
        default="/home/panda/downloads/torrents",
        description="Directory path where the torrent client saves completed downloads.",
    )
    no_certificate_check: bool = Field(
        default=False,
        description="Skip SSL certificate validation when communicating with the torrent client.",
    )


class FtpsSettings(BaseConfigModel):
    """Remote FTPS / SFTP connection settings for retrieving downloads from a remote seedbox.

    Entries of ``ftp_configs`` accept the same keys.
    """

    protocol: str = Field(
        default="ftps",
        description="Transfer protocol: 'ftps' (FTP over explicit TLS) or 'sftp' (SSH file transfer).",
    )
    user: str = Field(default="panda", description="Username on remote server.")
    passwd: str = Field(default="panda", description="Password on remote server (optional for SFTP with a key).")
    address: str = Field(
        default="remote.server.com",
        description="Remote server hostname or IP address, optionally as 'host:port'.",
    )
    port: int | None = Field(
        default=None,
        description="Remote server port. Defaults to 21 for FTPS and 22 for SFTP (or the port in 'address').",
    )
    remote_torrent_dir: str = Field(
        default="/home/pandaremote/downloads/torrent",
        description=(
            "Directory on remote server where finished torrent downloads are located. "
            "An ftp_configs entry can set its own, otherwise it uses the one in 'ftps'."
        ),
    )
    bind_host: str | None = Field(
        default=None,
        description="Optional local IP address to bind to when opening remote connections.",
    )
    bind_port: int | None = Field(
        default=None,
        description="Optional local port to bind to when opening remote connections.",
    )
    no_certificate_check: bool = Field(
        default=False,
        description=(
            "FTPS: skip SSL/TLS certificate validation for self-signed remote certificates. "
            "SFTP: accept the server's SSH host key without checking it against known_hosts."
        ),
    )
    key_filename: str | None = Field(
        default=None,
        description="SFTP only: path to a private key file used for authentication.",
    )
    key_passphrase: str | None = Field(
        default=None,
        description="SFTP only: passphrase of the private key in key_filename, if encrypted.",
    )
    known_hosts_file: str | None = Field(
        default=None,
        description="SFTP only: known_hosts file with the server's host key, loaded besides ~/.ssh/known_hosts.",
    )

    @field_validator("protocol", mode="before")
    @classmethod
    def _validate_protocol(cls, value: Any) -> str:
        protocol = str(value or "ftps").strip().lower()
        if protocol not in ("ftps", "sftp"):
            raise ValueError("protocol must be 'ftps' or 'sftp'")
        return protocol


class ArchiveDownloadQueueSettings(BaseConfigModel):
    """Scheduler settings for background HTTP archive downloads."""

    enable: bool = Field(
        default=True,
        alias="queue_archive_downloads",
        description="Enable background archive download queue scheduler.",
    )
    startup: bool = Field(
        default=True,
        description="Automatically start archive download queue scheduler on worker launch.",
    )
    cycle_timer: float = Field(
        default=2.0,
        description="Cycle interval (in seconds) between queue processing steps.",
    )
    parallel_downloaders: int = Field(
        default=1,
        description="Maximum concurrent downloads allowed by the queue scheduler.",
    )


class RetentionSettings(BaseConfigModel):
    """Database retention and automated pruning settings."""

    enabled: bool = Field(
        default=False,
        description="Enable automatic periodic database pruning scheduler.",
    )
    schedule_interval_hours: float = Field(
        default=24.0,
        description="Cycle timer in hours between automatic pruning runs.",
    )
    task_queue_days: int = Field(
        default=30,
        description="Retention in days for completed, failed, and cancelled background tasks (0 to disable).",
    )
    download_event_days: int = Field(
        default=30,
        description="Retention in days for finished and failed download events (0 to disable).",
    )
    event_log_days: int = Field(
        default=90,
        description="Retention in days for activity event logs (0 to disable).",
    )
    status_log_days: int = Field(
        default=30,
        description="Retention in days for application server status logs (0 to disable).",
    )
    processed_links_days: int = Field(
        default=180,
        description=(
            "Retention in days for crawler processed links history (0 to disable). Links older than this are "
            "crawled again, so 'stop on seen links' and 'already seen links' modes no longer recognise them."
        ),
    )
    history_days: int = Field(
        default=0,
        description=(
            "Retention in days for Gallery/Archive change log entries (0, the default, keeps them forever). "
            "Only real changes are stored, so keeping them for long is cheap."
        ),
    )
    reading_history_days: int = Field(
        default=0,
        description=(
            "Retention in days for reading sessions of the image viewer (0, the default, keeps them forever). "
            "The per-page totals aren't pruned: there's one row per page read, so they don't grow over time."
        ),
    )
    session_days: int = Field(
        default=1,
        description=(
            "Retention in days after expiry for expired Django sessions in django_session (0 to disable). "
            "Sessions whose expire_date is older than this many days ago are pruned in batches."
        ),
    )
    chunk_size: int = Field(
        default=5000,
        description="Batch size for batch deletions to prevent database locking.",
    )


DEFAULT_MANGA_EXTRACTOR_ARCHIVE_FIELDS: list[str] = [
    "total_pages",
    "spread_pages_count",
    "color_pages_count",
    "total_panels",
    "total_bubbles",
    "total_words",
    "total_characters",
    "average_bubbles_per_page",
    "average_dialogue_density",
    "estimated_reading_time_minutes",
]

DEFAULT_MANGA_EXTRACTOR_IMAGE_FIELDS: list[str] = [
    "is_spread",
    "spread_confidence",
    "color_type",
    "visual_density",
    "panel_count",
    "panel_layout",
    "bubble_count",
    "dialogue_density",
    "word_count",
    "char_count",
    "transcript",
    "bubble_transcripts",
    "bubbles",
    "width",
    "height",
    "japanese_metrics.kanji_count",
    "japanese_metrics.hiragana_count",
    "japanese_metrics.katakana_count",
    "japanese_metrics.kanji_ratio",
    "japanese_metrics.estimated_jlpt_level",
]


class AdminReportSettings(BaseConfigModel):
    """Scheduler that emails the admin report to the staff users who enabled it."""

    enable: bool = Field(
        default=False,
        description="Enable the scheduler that sends the admin report emails (needs mail_logging).",
    )
    check_interval_minutes: float = Field(
        default=15.0,
        gt=0,
        description="Minutes between checks for reports that are due.",
    )


class ReadingHistorySettings(BaseConfigModel):
    """Reading history recorded by the image viewer (/new-image-viewer/) for the users who turn it on.

    Only the viewer records it, and only for logged-in users who enabled it on their profile (and didn't pause it in
    the viewer). Image requests and the other archive pages are never recorded.
    """

    enable: bool = Field(
        default=False,
        description=(
            "Let users record their reading history in the image viewer. Each user still has to turn it on in their "
            "profile."
        ),
    )
    min_view_seconds: float = Field(
        default=1.5,
        ge=0,
        description="Seconds a page must be on screen to count as viewed, so flipping through pages doesn't count.",
    )
    max_view_seconds: float = Field(
        default=300.0,
        gt=0,
        description="Longest time one view of a page can add, so a viewer left open doesn't count as hours of reading.",
    )
    session_gap_minutes: float = Field(
        default=30.0,
        gt=0,
        description="Minutes without reading an archive after which reading it again starts a new session.",
    )
    max_session_views: int = Field(
        default=5000,
        ge=0,
        description=(
            "Most page views kept in a session's page sequence. Later views still count in the session and page "
            "totals."
        ),
    )


class ColdStorageSettings(BaseConfigModel):
    """Cold tier for archives in S3-compatible object storage (OVH Object Storage, Backblaze B2, MinIO...).

    Offloaded archives keep their file name under ``local_prefix`` (relative to MEDIA_ROOT), e.g.
    ``galleries/hath_dls/a.zip`` becomes ``galleries/cold/galleries/hath_dls/a.zip``, stored in the bucket as
    ``<key_prefix>galleries/hath_dls/a.zip``. Mounting the bucket read-only at ``MEDIA_ROOT/<local_prefix>`` (rclone,
    mountpoint-s3) keeps the tools that read the file directly working.
    """

    enable: bool = Field(
        default=False,
        description=(
            "Enable the archive cold storage: offloading/restoring archives and serving downloads of offloaded "
            "archives with presigned URLs."
        ),
    )
    endpoint_url: str = Field(
        default="",
        description="S3 endpoint URL, e.g. https://s3.gra.io.cloud.ovh.net or https://s3.us-west-004.backblazeb2.com.",
    )
    region: str = Field(default="us-east-1", description="S3 region used to sign requests, e.g. 'gra' for OVH GRA.")
    bucket: str = Field(default="", description="Bucket that holds the offloaded archives. Keep it private.")
    access_key_id: str = Field(default="", description="S3 access key id (or env COLD_STORAGE_ACCESS_KEY_ID).")
    secret_access_key: str = Field(
        default="", description="S3 secret access key (or env COLD_STORAGE_SECRET_ACCESS_KEY)."
    )
    addressing_style: str = Field(
        default="path",
        description="'path' (https://endpoint/bucket/key) or 'virtual' (https://bucket.endpoint/key).",
    )
    key_prefix: str = Field(
        default="",
        description="Prefix for the object keys inside the bucket, e.g. 'archives/'. Empty uses the bucket root.",
    )
    local_prefix: str = Field(
        default="galleries/cold",
        description=(
            "Path, relative to MEDIA_ROOT, that offloaded archive file names are moved under. It identifies "
            "offloaded archives, so don't change it once archives were offloaded. Optional mount point of the bucket."
        ),
    )
    redirect_downloads: bool = Field(
        default=True,
        description=(
            "Redirect downloads of offloaded archives to presigned bucket URLs. When false, they are served like "
            "local files (X-Accel-Redirect), which needs the bucket mounted at MEDIA_ROOT/<local_prefix>."
        ),
    )
    presigned_url_expiry: int = Field(
        default=21600,
        gt=0,
        le=604800,
        description=(
            "Seconds a presigned download URL stays valid (max 7 days). Download managers resume with the URL they "
            "were redirected to, so keep it long enough for a slow download."
        ),
    )
    part_size_mb: int = Field(
        default=64,
        ge=5,
        description="Multipart upload part size in MiB; files up to this size are uploaded in a single request.",
    )
    timeout: float = Field(default=120.0, gt=0, description="Timeout in seconds for each request to the bucket.")

    @field_validator("addressing_style", mode="before")
    @classmethod
    def _validate_addressing_style(cls, value: Any) -> str:
        style = str(value or "path").strip().lower()
        if style not in ("path", "virtual"):
            raise ValueError("addressing_style must be 'path' or 'virtual'")
        return style

    @field_validator("local_prefix", mode="before")
    @classmethod
    def _validate_local_prefix(cls, value: Any) -> str:
        prefix = str(value or "").strip().strip("/")
        if not prefix or ".." in prefix.split("/"):
            raise ValueError("local_prefix must be a relative path inside MEDIA_ROOT")
        return prefix

    def is_configured(self) -> bool:
        return bool(self.enable and self.endpoint_url and self.bucket and self.access_key_id and self.secret_access_key)


class MangaExtractorRequestConfig(BaseConfigModel):
    """Parameters sent to the external manga-extractor REST API when submitting jobs."""

    preset: str = Field(
        default="full",
        description="Extraction preset ('quick', 'layout', 'stats', 'full').",
    )
    features: list[str] = Field(
        default_factory=list,
        description="Optional explicit feature list overriding preset (e.g. ['page_metadata', 'panel_detection', 'ocr_text_metrics']).",
    )
    language_hint: str = Field(
        default="auto",
        description="Language hint for OCR ('auto' derives from archive language tags and falls back to 'ja', or explicit 'ja', 'en', 'zh', 'ko').",
    )
    detector_backend: str = Field(
        default="default",
        description="Bubble/text detector backend ('default' or 'comic_text_detector').",
    )
    ocr_max_dimension: int | None = Field(
        default=None,
        description="Optional maximum image dimension for OCR downscaling (null uses service default).",
    )
    ocr_space_threshold: float | None = Field(
        default=None,
        description="Optional CTC word-space probability threshold (0.01-0.50, default 0.04) for compressed horizontal text in vertical manga bubbles.",
    )
    use_cache: bool = Field(
        default=True,
        description="Allow manga-extractor to use its SHA-256 disk result cache.",
    )


class MangaExtractorStorageConfig(BaseConfigModel):
    """Controls which extracted properties are persisted to ItemProperties(tag='manga-extractor')."""

    save_archive_summary: bool = Field(
        default=True,
        alias="store_archive_summary",
        description="Save gallery/archive-level summary metrics on the Archive record.",
    )
    archive_fields: list[str] = Field(
        default_factory=lambda: list(DEFAULT_MANGA_EXTRACTOR_ARCHIVE_FIELDS),
        description="Archive summary fields to store as ItemProperties(tag='manga-extractor'). Use ['*'] to store all returned summary fields.",
    )
    save_image_results: bool = Field(
        default=True,
        alias="store_image_results",
        description="Save per-page extraction metrics on each Image record.",
    )
    image_fields: list[str] = Field(
        default_factory=lambda: list(DEFAULT_MANGA_EXTRACTOR_IMAGE_FIELDS),
        description="Image result fields to store as ItemProperties(tag='manga-extractor'). Supports dot-paths (e.g. 'japanese_metrics.difficulty') or ['*'] for all scalar fields.",
    )
    prune_removed_fields: bool = Field(
        default=True,
        description="Remove previously stored 'manga-extractor' ItemProperties on the archive/images that are no longer in archive_fields or image_fields when re-extracting.",
    )
    max_value_length: int = Field(
        default=0,
        ge=0,
        description="Optional maximum character length for stored ItemProperties values (0 = unlimited).",
    )

    @property
    def store_archive_summary(self) -> bool:
        return self.save_archive_summary

    @store_archive_summary.setter
    def store_archive_summary(self, value: bool) -> None:
        self.save_archive_summary = bool(value)

    @property
    def store_image_results(self) -> bool:
        return self.save_image_results

    @store_image_results.setter
    def store_image_results(self, value: bool) -> None:
        self.save_image_results = bool(value)

    def update_from_dict(self, data: dict[str, Any]) -> None:
        super().update_from_dict(data)
        if "store_archive_summary" in data:
            self.save_archive_summary = bool(data["store_archive_summary"])
        if "store_image_results" in data:
            self.save_image_results = bool(data["store_image_results"])


class MangaExtractorProfile(BaseConfigModel):
    """Configuration profile containing request and storage parameters for manga-extractor."""

    name: str = Field(
        default="",
        description="Optional human-readable label for this profile shown in the UI (falls back to dictionary key if omitted).",
    )
    description: str = Field(
        default="",
        description="Optional description explaining when this profile should be used.",
    )
    request_config: MangaExtractorRequestConfig = Field(
        default_factory=MangaExtractorRequestConfig,
        description="Request parameters sent to manga-extractor when submitting jobs.",
    )
    storage_config: MangaExtractorStorageConfig = Field(
        default_factory=MangaExtractorStorageConfig,
        description="Storage rules controlling which returned metrics are saved to ItemProperties.",
    )

    def get_label(self, fallback_key: str = "") -> str:
        """Return the display label for this profile."""
        if self.name and self.name.strip():
            return self.name.strip()
        return fallback_key or "default"


class MangaExtractorSettings(BaseConfigModel):
    """External manga-extractor service integration for contextual archive and page analysis."""

    enable: bool = Field(
        default=False,
        description="Enable integration with the external manga-extractor REST service.",
    )
    url: str = Field(
        default="http://localhost:8000",
        description="Base URL of the manga-extractor HTTP server.",
    )
    auth_token: str = Field(
        default="",
        description="Optional authentication token/password for the manga-extractor service (sent as 'Authorization: Bearer <token>').",
    )
    run_on_new_archive: bool = Field(
        default=False,
        description="Automatically enqueue contextual extraction on the background worker when a new archive is ingested.",
    )
    timeout: float = Field(
        default=600.0,
        description="Maximum time (in seconds) to wait for a manga-extractor job to complete.",
    )
    poll_interval: float = Field(
        default=2.0,
        description="Polling interval (in seconds) when waiting for a manga-extractor job.",
    )
    default_profile: str = Field(
        default="default",
        description="Name of the default profile triggered by the main Extract Context button.",
    )
    background_profile: str = Field(
        default="default",
        description="Name of the profile to use when running in the background (e.g. run_on_new_archive).",
    )
    profiles: dict[str, MangaExtractorProfile] = Field(
        default_factory=dict,
        description="Named configuration profiles for manga-extractor extraction and storage options.",
    )
    request_config: MangaExtractorRequestConfig = Field(
        default_factory=MangaExtractorRequestConfig,
        description="Default request parameters (used if no profile is selected or for backward compatibility).",
    )
    storage_config: MangaExtractorStorageConfig = Field(
        default_factory=MangaExtractorStorageConfig,
        description="Default storage rules (used if no profile is selected or for backward compatibility).",
    )

    def model_post_init(self, __context: Any) -> None:
        super().model_post_init(__context)
        if not self.profiles:
            self.profiles["default"] = MangaExtractorProfile(
                name="default",
                request_config=self.request_config,
                storage_config=self.storage_config,
            )

    def get_profile(self, name: str | None = None) -> MangaExtractorProfile:
        """Resolve a profile by name, falling back to default_profile or default profile."""
        target = (name or "").strip()
        if target and target in self.profiles:
            return self.profiles[target]
        if self.default_profile and self.default_profile in self.profiles:
            return self.profiles[self.default_profile]
        if "default" in self.profiles:
            return self.profiles["default"]
        if self.profiles:
            return next(iter(self.profiles.values()))
        return MangaExtractorProfile(
            name="default",
            request_config=self.request_config,
            storage_config=self.storage_config,
        )

    def get_background_profile(self) -> MangaExtractorProfile:
        """Resolve the profile configured for background tasks."""
        return self.get_profile(self.background_profile or self.default_profile)

    def get_profile_choices(self) -> dict[str, str]:
        """Return a mapping of profile_key -> display_label."""
        if not self.profiles:
            return {"default": "Default"}
        return {key: prof.get_label(key) for key, prof in self.profiles.items()}

    def get_auth_token(self) -> str:
        """Resolve the authentication token from config or standard environment variables."""
        if self.auth_token and self.auth_token.strip():
            return self.auth_token.strip()
        for env_var in ("MANGA_EXTRACTOR_AUTH_TOKEN", "AUTH_TOKEN", "MANGA_EXTRACTOR_TOKEN", "API_TOKEN"):
            val = os.environ.get(env_var, "").strip()
            if val:
                return val
        return ""

    def get_headers(self) -> dict[str, str]:
        """Return HTTP headers for requests to manga-extractor."""
        token = self.get_auth_token()
        if token:
            return {"Authorization": f"Bearer {token}"}
        return {}

    def update_from_dict(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        super().update_from_dict(data)
        if "token" in data and not self.auth_token and data["token"]:
            self.auth_token = str(data["token"]).strip()
        if "profiles" in data and isinstance(data["profiles"], dict):
            parsed_profiles: dict[str, MangaExtractorProfile] = {}
            for p_key, p_val in data["profiles"].items():
                if isinstance(p_val, MangaExtractorProfile):
                    parsed_profiles[p_key] = p_val
                elif isinstance(p_val, dict):
                    profile_obj = MangaExtractorProfile()
                    profile_obj.update_from_dict(p_val)
                    if not profile_obj.name:
                        profile_obj.name = p_key
                    parsed_profiles[p_key] = profile_obj
            self.profiles = parsed_profiles

        if not self.profiles:
            self.profiles["default"] = MangaExtractorProfile(
                name="default",
                request_config=self.request_config,
                storage_config=self.storage_config,
            )

        def_prof = self.get_profile(self.default_profile)
        if "request_config" not in data and "storage_config" not in data:
            self.request_config = def_prof.request_config
            self.storage_config = def_prof.storage_config
        else:
            def_prof.request_config = self.request_config
            def_prof.storage_config = self.storage_config


# ============================================================================
# Provider Models
# ============================================================================


def parse_ssl_verify(value: Any) -> bool | str:
    """A ssl_verify setting as requests' verify: a boolean, or the path of a CA bundle (empty or null: True)."""
    if isinstance(value, bool):
        return value
    if value is None:
        return True
    text = str(value).strip()
    if text.lower() in ("", "true", "yes", "on", "1"):
        return True
    if text.lower() in ("false", "no", "off", "0"):
        return False
    return text


class BaseProviderGeneralSettings(BaseConfigModel):
    proxy: str = Field(default="", description="HTTP/HTTPS proxy server URL for this provider.")
    ssl_verify: bool | str = Field(
        default=True,
        description="HTTPS certificate verification: true (Python's bundled CAs), false (don't verify), or the path "
        "to a CA bundle file, e.g. the system's /etc/ssl/certs/ca-certificates.crt.",
    )
    timeout_timer: int = Field(default=25, description="HTTP request timeout (in seconds).")
    wait_timer: float = Field(default=6.0, description="Rate-limit wait timer (in seconds) between requests.")
    stop_page_number: int | None = Field(default=None, description="Maximum page number to scrape when crawling.")
    stop_on_seen_links: bool = Field(default=False, description="Stop processing when encountering a link seen before.")
    autoupdater_enable: bool = Field(default=False, description="Enable metadata autoupdater for this provider.")
    autoupdater_timer: float = Field(default=0.0, description="Cycle timer for autoupdater.")
    autoupdater_buffer_back: int = Field(default=0, description="Days back for autoupdater filtering.")
    autoupdater_buffer_after: int = Field(default=0, description="Days after for autoupdater filtering.")
    queue_archive_downloads: bool | None = Field(
        default=None, description="Override global archive download queueing for this provider."
    )
    max_parallel_archive_downloads: int = Field(
        default=1, description="Maximum parallel archive downloads for this provider."
    )

    @field_validator("ssl_verify", mode="before")
    @classmethod
    def _validate_ssl_verify(cls, v: Any) -> bool | str:
        return parse_ssl_verify(v)

    @field_validator("proxy", mode="before")
    @classmethod
    def _validate_proxy(cls, v: Any) -> str:
        return str(v) if v else ""

    @model_validator(mode="before")
    @classmethod
    def _apply_legacy_stop_on_seen_link(cls, data: Any) -> Any:
        if isinstance(data, dict) and "stop_on_seen_links" not in data and "stop_on_seen_link" in data:
            new_data = dict(data)
            new_data["stop_on_seen_links"] = _parse_bool(new_data["stop_on_seen_link"])
            return new_data
        return data

    def update_from_dict(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        normalized = dict(data)
        if "stop_on_seen_links" not in normalized and "stop_on_seen_link" in normalized:
            normalized["stop_on_seen_links"] = _parse_bool(normalized.pop("stop_on_seen_link"))
        if "ssl_verify" in normalized and normalized["ssl_verify"] is None:
            normalized["ssl_verify"] = True
        super().update_from_dict(normalized)


class GenericLocationsSettings(BaseConfigModel):
    archive_dl_folder: str = Field(default="", description="Provider-specific archive download directory override.")
    torrent_dl_folder: str = Field(default="", description="Provider-specific torrent download directory override.")


class BaseProviderConfig(BaseConfigModel):
    """Base provider configuration for standard providers without custom extra sections."""

    cookies: dict[str, Any] = Field(default_factory=dict, description="Session cookies for provider.")
    headers: dict[str, Any] = Field(default_factory=dict, description="Custom HTTP headers for provider requests.")
    proxies: dict[str, Any] = Field(default_factory=dict, description="Custom HTTP/HTTPS proxy mapping for provider.")
    general: BaseProviderGeneralSettings = Field(default_factory=BaseProviderGeneralSettings)
    locations: GenericLocationsSettings = Field(default_factory=GenericLocationsSettings)


class PandaProviderGeneralSettings(BaseProviderGeneralSettings):
    proceed_with_download_if_lowest_cost: bool = Field(
        default=False,
        description="Check cost of H@H and direct archive downloads, proceeding only with the lowest or equal cost.",
    )
    stop_page_number: int | None = Field(
        default=None,
        description="Maximum page number to stop crawling at when scanning gallery feeds.",
    )
    stop_on_seen_links: bool = Field(
        default=False,
        description="Stop processing when encountering a link seen before.",
    )
    accepted_rss_categories: list[Any] = Field(
        default_factory=list,
        description="Pre-filter accepted gallery categories reported by upstream RSS.",
    )
    use_ex_for_fjord: bool = Field(
        default=False,
        description="Use ExHentai instead of E-Hentai for region-blocked/fjord galleries.",
    )
    auto_process_newer: bool = Field(
        default=False,
        description="Automatically process newer revisions in a gallery chain when discovered.",
    )
    auto_process_first: bool = Field(
        default=False,
        description="Automatically download the first original version in a gallery chain.",
    )
    auto_process_parent: bool = Field(
        default=False,
        description="Automatically download the direct parent gallery.",
    )
    mark_relationships: bool = Field(
        default=False,
        description="Create review marks linking discovered parent/child relationships.",
    )
    confirm_files_after_download: bool = Field(
        default=False,
        description="Verify downloaded files against provider file lists upon completion.",
    )
    maximum_gp_cost_for_dls: float | None = Field(
        default=None,
        description="Maximum GP cost allowable for H@H and archive downloads (0 = free only, null = disabled).",
    )
    maximum_gp_mb_ratio_for_dls: float | None = Field(
        default=None,
        description="Maximum GP per Megabyte ratio allowable for downloads (null = disabled).",
    )

    @field_validator("accepted_rss_categories", mode="before")
    @classmethod
    def _validate_accepted_rss_categories(cls, v: Any) -> list[Any]:
        if v is None:
            return []
        if isinstance(v, (list, tuple)):
            return list(v)
        return [v]


class PandaProviderLocationsSettings(GenericLocationsSettings):
    hath_dl_folder: str = Field(
        default="",
        description="Relative subdirectory under media_root where H@H downloads are stored.",
    )
    local_hath_folder: str = Field(
        default="",
        description="Local filesystem directory where local H@H client stores completed files.",
    )
    remote_hath_dir: str = Field(
        default="",
        description="Directory on remote FTPS server where H@H downloads are located.",
    )


class PandaProviderApiSettings(BaseConfigModel):
    concurrent_limit: int = Field(
        default=4,
        description="Maximum concurrent API calls made to E-Hentai/ExHentai API (recommended 4-5).",
    )
    wait_limit: float = Field(
        default=5.5,
        description="Minimum seconds to wait between API calls to prevent rate limits (recommended 5.0+).",
    )


class PandaProviderCookiesSettings(BaseConfigModel):
    ipb_member_id: str = Field(default="", description="ExHentai member ID cookie ('ipb_member_id').")
    ipb_pass_hash: str = Field(default="", description="ExHentai password hash cookie ('ipb_pass_hash').")
    yay: str = Field(default="", description="ExHentai session cookie ('yay').")
    uconfig: str = Field(default="", description="ExHentai user configuration cookie ('uconfig').")


class PandaProviderConfig(BaseProviderConfig):
    """Provider configuration for E-Hentai and ExHentai."""

    general: PandaProviderGeneralSettings = Field(default_factory=PandaProviderGeneralSettings)
    locations: PandaProviderLocationsSettings = Field(default_factory=PandaProviderLocationsSettings)
    api: PandaProviderApiSettings = Field(default_factory=PandaProviderApiSettings)


class FakkuProviderGeneralSettings(BaseProviderGeneralSettings):
    get_posted_date_from_feed: bool = Field(default=False, description="Extract posted date from RSS feed.")
    get_posted_date_from_wayback: bool = Field(
        default=False, description="Query Wayback Machine for historical release dates."
    )


class FakkuProviderConfig(BaseProviderConfig):
    """Provider configuration for FAKKU."""

    general: FakkuProviderGeneralSettings = Field(default_factory=FakkuProviderGeneralSettings)


class DoujinshiMirrorProviderGeneralSettings(BaseProviderGeneralSettings):
    url: str = Field(
        default="",
        description="Base URL of the doujinshi-browser server mirroring doujinshi.org. Empty disables the provider.",
    )
    wait_timer: float = Field(
        default=1.0, description="Rate-limit wait timer (in seconds) between requests. The mirror has no limits."
    )

    @field_validator("url", mode="before")
    @classmethod
    def _validate_url(cls, v: Any) -> str:
        return str(v).strip() if v else ""


class DoujinshiMirrorProviderConfig(BaseProviderConfig):
    """Provider configuration for the doujinshi.org mirror (doujinshi-browser)."""

    general: DoujinshiMirrorProviderGeneralSettings = Field(default_factory=DoujinshiMirrorProviderGeneralSettings)


class NhentaiProviderCookiesSettings(BaseConfigModel):
    sessionid: str = Field(default="", description="NHentai sessionid cookie required for torrent downloads.")


class NhentaiProviderConfig(BaseProviderConfig):
    """Provider configuration for NHentai."""


class ChaikaProviderGeneralSettings(BaseProviderGeneralSettings):
    url: str = Field(default="https://panda.chaika.moe/", description="Base URL for Chaika provider.")
    metadata_url: str = Field(default="https://panda.chaika.moe/", description="Metadata API URL for Chaika.")
    feed_url: str = Field(
        default="https://panda.chaika.moe/api/?gsp=", description="RSS/API feed URL for latest additions."
    )
    metadata_only: bool = Field(
        default=False,
        description="Only create the galleries from the crawled metadata, never pass their archives to the "
        "downloaders. For instances that keep a metadata copy of another one, without its archives.",
    )
    keep_source_status: bool = Field(
        default=False,
        description="Create the galleries with their status in the crawled instance (deleted ones as deleted, sent by "
        "its API to authenticated requests). Off: every new gallery is created as normal.",
    )


class ChaikaProviderConfig(BaseProviderConfig):
    """Provider configuration for Chaika.moe."""

    general: ChaikaProviderGeneralSettings = Field(default_factory=ChaikaProviderGeneralSettings)


class MegaProviderGeneralSettings(BaseProviderGeneralSettings):
    megadl_executable_path: str = Field(default="", description="Custom executable path to megatools/megadl binary.")
    megadl_executable_name: str = Field(default="megatools", description="Executable name for Mega downloads.")
    extra_megadl_arguments: list[str] = Field(
        default_factory=list, description="Pipe-separated ('|') additional arguments for megatools."
    )

    @field_validator("extra_megadl_arguments", mode="before")
    @classmethod
    def _validate_extra_megadl_arguments(cls, v: Any) -> list[str]:
        if not v:
            return []
        if isinstance(v, str):
            return v.split("|")
        if isinstance(v, (list, tuple)):
            return [str(x) for x in v]
        return [str(v)]


class MegaProviderConfig(BaseProviderConfig):
    """Provider configuration for Mega.nz archives."""

    general: MegaProviderGeneralSettings = Field(default_factory=MegaProviderGeneralSettings)


class GenericProviderConfig(BaseProviderConfig):
    """Provider configuration for generic/fallback downloads."""


class ProvidersConfig(BaseConfigModel):
    """Per-provider specific configuration mappings."""

    fakku: FakkuProviderConfig = Field(default_factory=FakkuProviderConfig)
    doujinshi_mirror: DoujinshiMirrorProviderConfig = Field(default_factory=DoujinshiMirrorProviderConfig)
    nhentai: NhentaiProviderConfig = Field(default_factory=NhentaiProviderConfig)
    panda: PandaProviderConfig = Field(default_factory=PandaProviderConfig)
    chaika: ChaikaProviderConfig = Field(default_factory=ChaikaProviderConfig)
    mega: MegaProviderConfig = Field(default_factory=MegaProviderConfig)
    nyaa: GenericProviderConfig = Field(default_factory=GenericProviderConfig)
    nexus: GenericProviderConfig = Field(default_factory=GenericProviderConfig)
    generic: GenericProviderConfig = Field(default_factory=GenericProviderConfig)
    irodori: BaseProviderConfig = Field(default_factory=BaseProviderConfig)
    j18: BaseProviderConfig = Field(default_factory=BaseProviderConfig)
    twodmarket: BaseProviderConfig = Field(default_factory=BaseProviderConfig)
    wanimagazine: BaseProviderConfig = Field(default_factory=BaseProviderConfig)


# ============================================================================
# Root Configuration Model
# ============================================================================


class PandaGalleryConfig(BaseConfigModel):
    """Root configuration model representing the entire Panda Backup settings file (settings.yaml / default.yaml)."""

    requests_headers: dict[str, Any] = Field(
        default_factory=lambda: {
            "user-agent": "Mozilla/5.0 (Windows NT 6.3; WOW64; rv:38.0) Gecko/20100101 Firefox/38.0"
        },
        description="Custom HTTP request headers applied globally across all outgoing scraper requests.",
    )
    general: GeneralSettings = Field(
        default_factory=GeneralSettings,
        description="General configuration options for database, workers, rate limits, and download handling.",
    )
    cloning_image_tool: CloningImageToolSettings = Field(
        default_factory=CloningImageToolSettings,
        description="Tool configuration for external image post-processing during archive cloning.",
    )
    archive_analysis: ArchiveAnalysisSettings = Field(
        default_factory=ArchiveAnalysisSettings,
        description="External archive quality, bloat, and upscale analysis tools for /archive-analysis/.",
    )
    archive_recreation: ArchiveRecreationSettings = Field(
        default_factory=ArchiveRecreationSettings,
        description="External archive recreation / optimization tools, from analysis results or at ingestion.",
    )
    allowed: AllowedSettings = Field(
        default_factory=AllowedSettings,
        description="Operational permission flags for redownloads, metadata overwrites, and conversions.",
    )
    matchers: dict[str, int] = Field(
        default_factory=lambda: {
            "panda_title": -2,
            "panda_cover": -1,
            "panda_image": -1,
            "chaika_hash": 1,
            "chaika_main_title": 2,
            "chaika_main_clean_title": 3,
            "chaika_meta_title": 4,
            "chaika_size": 5,
        },
        description="Priority mapping of matchers (negative values disable matcher; positive values define priority order ascending).",
    )
    downloaders: dict[str, int] = Field(
        default_factory=lambda: {
            "chaika_archive": 5,
            "panda_archive": 4,
            "panda_torrent": 3,
            "panda_hath": -1,
            "panda_info": -1,
        },
        description="Priority mapping of downloaders (negative values disable downloader; positive values define priority order ascending).",
    )
    custom_downloaders: dict[str, Any] = Field(
        default_factory=dict,
        description="Custom virtual downloaders chaining multiple downloaders with custom priorities.",
    )
    auto_wanted: AutoWantedSettings = Field(
        default_factory=AutoWantedSettings,
        description="Background wanted gallery discovery scheduler.",
    )
    pushover: PushoverSettings = Field(
        default_factory=PushoverSettings,
        description="Deprecated: the old global Pushover setup, only used to import it as a notification channel.",
    )
    notifications: NotificationSettings = Field(
        default_factory=NotificationSettings,
        description="Delivery of the notifications users set up on their profile (Pushover, webhooks, email).",
    )
    backlog_search: BacklogSearchSettings = Field(
        default_factory=BacklogSearchSettings,
        description="Search feeds to periodically query for historical missing works.",
    )
    mail_logging: MailSettings = Field(
        default_factory=MailSettings,
        description="SMTP error alerts and submission email notifications.",
    )
    elasticsearch: ElasticSearchSettings = Field(
        default_factory=ElasticSearchSettings,
        description="Elasticsearch 8.x search cluster integration.",
    )
    gallery_dl: GalleryDLSettings = Field(
        default_factory=GalleryDLSettings,
        description="External gallery-dl downloader configuration.",
    )
    autoupdater: AutoUpdaterSettings = Field(
        default_factory=AutoUpdaterSettings,
        description="Automatic metadata updater for existing archives.",
    )
    match_params: MatchParamsSettings = Field(
        default_factory=MatchParamsSettings,
        description="Matching engine settings and CRC32 duplicate handling.",
    )
    locations: LocationsSettings = Field(
        default_factory=LocationsSettings,
        description="Filesystem root storage directories and download subfolders.",
    )
    database: DatabaseSettings = Field(
        default_factory=DatabaseSettings,
        description="Database connection credentials for PostgreSQL.",
    )
    torrent: TorrentSettings = Field(
        default_factory=TorrentSettings,
        description="Torrent client RPC connection details (Transmission / qBittorrent).",
    )
    ftps: FtpsSettings = Field(
        default_factory=FtpsSettings,
        description="Remote FTPS / SFTP seedbox connection details.",
    )
    ftp_configs: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Named connection configs referenced by download_ftp_torrent / download_ftp_hath. Each one takes the "
            "same keys as 'ftps', including 'protocol' ('ftps' or 'sftp'). A missing 'remote_torrent_dir' falls back to the one in 'ftps'. "
            "Names not defined here use 'ftps'."
        ),
    )
    webserver: WebServerSettings = Field(
        default_factory=WebServerSettings,
        description="WSGI web server configuration (Gunicorn / Waitress).",
    )
    urls: UrlSettings = Field(
        default_factory=UrlSettings,
        description="URL prefixes, proxy headers, CORS, and public endpoints.",
    )
    monitored_links: MonitoredLinksSettings = Field(
        default_factory=MonitoredLinksSettings,
        description="Monitored links polling subsystem control.",
    )
    archive_download_queue: ArchiveDownloadQueueSettings | None = Field(
        default_factory=ArchiveDownloadQueueSettings,
        description="Background archive download queue scheduler settings.",
    )
    retention: RetentionSettings = Field(
        default_factory=RetentionSettings,
        description="Database retention and automated pruning configuration.",
    )
    admin_report: AdminReportSettings = Field(
        default_factory=AdminReportSettings,
        description="Admin report email scheduler.",
    )
    reading_history: ReadingHistorySettings = Field(
        default_factory=ReadingHistorySettings,
        description="Reading history recorded by the image viewer.",
    )
    cold_storage: ColdStorageSettings = Field(
        default_factory=ColdStorageSettings,
        description="Archive cold tier in S3-compatible object storage.",
    )
    manga_extractor: MangaExtractorSettings = Field(
        default_factory=MangaExtractorSettings,
        description="External manga-extractor service integration for contextual archive and page analysis.",
    )
    providers: ProvidersConfig = Field(
        default_factory=ProvidersConfig,
        description="Per-provider specific configuration sections.",
    )


# ============================================================================
# Helpers: Schema Generation & Default YAML Generation
# ============================================================================


def get_config_schema() -> dict[str, Any]:
    """Generate and return the full JSON Schema dictionary for the Panda Backup configuration."""
    return PandaGalleryConfig.model_json_schema()


def generate_default_yaml_content() -> str:
    """Generate a comprehensive, fully-commented default.yaml configuration file

    string documenting all global and per-provider parameters, their descriptions,
    allowed values, and defaults.
    """
    return """# ==============================================================================
# Panda Backup (Panda Gallery) — Default Configuration File
#
# This file defines all system, database, worker, network, security, and
# per-provider configuration settings.
#
# Schema validation: Managed by Pydantic configuration models in
# `core/base/config_models.py`.
# ==============================================================================

# Global HTTP Request Headers
# Mask every outgoing web request with custom headers (e.g. User-Agent).
requests_headers:
  user-agent: "Mozilla/5.0 (Windows NT 6.3; WOW64; rv:38.0) Gecko/20100101 Firefox/38.0"

# ------------------------------------------------------------------------------
# General Settings
# Core system options, database engine, rate limits, and worker lifecycle.
# ------------------------------------------------------------------------------
general:
  # Database backend engine to use. Supported options: 'postgresql'.
  # Note: SQLite and MySQL are unsupported.
  # Default: postgresql
  db_engine: postgresql

  # File glob filters used when scanning local directories for new archives.
  # Allows accepting alternative ZIP extensions (e.g. CBZ).
  # Default: ['*.zip']
  filename_filter:
    - '*.zip'

  # Django secret key used for cryptographic signing, cookies, and tokens. Do not use '%' here.
  # If left empty, a random key is generated on first start and persisted to '.django_secret_key'
  # in the config directory. Can also be set with the DJANGO_SECRET_KEY environment variable.
  django_secret_key: ""

  # Enable Django debug mode for detailed error stack traces. Must be false in production.
  # Default: false
  django_debug_mode: false

  # How finished downloads are handled:
  #   - 'local': files reside on the same machine.
  #   - 'remote': files are downloaded on a remote seedbox/server and retrieved via FTPS or SFTP
  #     (see 'protocol' in the 'ftps' section / 'ftp_configs').
  #   - 'local_copy': files are copied from the client download folder to media storage.
  #   - 'local_move': files are moved directly to media storage.
  #   - 'local_hardlink': files are hardlinked (requires same filesystem).
  # Default: local
  download_handler: local

  # Handler override for torrent downloads (empty string uses download_handler).
  # Default: ''
  download_handler_torrent: ''

  # Handler override for H@H downloads (empty string uses download_handler).
  # Default: ''
  download_handler_hath: ''

  # Named connection config key from 'ftp_configs' used for torrent transfers when handler is 'remote'.
  # A name not defined in 'ftp_configs' uses the 'ftps' section.
  # Default: default
  download_ftp_torrent: default

  # Named connection config key from 'ftp_configs' used for H@H transfers when handler is 'remote'.
  # A name not defined in 'ftp_configs' uses the 'ftps' section.
  # Default: default
  download_ftp_hath: default

  # Custom directory path for temporary extraction and download staging.
  # If null or empty, the system temporary directory (/tmp) is used.
  # Default: null
  temp_directory_path: null

  # Rate-limiting wait timer (in seconds) between web requests across scrapers.
  # Values below 5.0 seconds risk IP bans from upstream providers.
  # Default: 6.0
  wait_timer: 6.0

  # Timeout (in seconds) for outgoing HTTP requests before timing out.
  # Default: 25
  timeout_timer: 25

  # Maximum number of torrent/H@H downloads transferred into media storage at the same time
  # by the download progress checker (each remote transfer opens its own FTP connection).
  # Default: 4
  parallel_post_downloaders: 4

  # Maximum number of concurrent background HTTP archive downloads across providers.
  # Set to 0 to download archives synchronously inline (legacy behavior).
  # Set to 1 or more to enable the background archive download queue.
  # Default: 1
  parallel_archive_downloaders: 1

  # Explicit boolean toggle to queue archive HTTP downloads in the background queue.
  # Default: true
  queue_archive_downloads: true

  # Start the archive download queue scheduler on worker runner launch.
  # Default: true
  archive_download_queue_startup: true

  # Cycle interval (in seconds) for the archive download queue scheduler loop.
  # Default: 2.0
  archive_download_queue_cycle_timer: 2.0

  # Stall/inactivity timeout (in seconds) for queued HTTP archive downloads.
  # Slow downloads making steady progress continue without interruption; stalled
  # downloads with no progress for this duration are aborted and retried/failed.
  # Set to 0 to disable.
  # Default: 180.0
  archive_download_stall_timeout: 180.0

  # Stall/inactivity timeout (in seconds) for background TaskQueue jobs in WorkerRunner.
  # Set to 0 to disable.
  # Default: 1800.0
  worker_task_stall_timeout: 1800.0

  # Start the download progress checker scheduler on worker startup.
  # Default: true
  download_progress_checker_startup: true

  # Polling interval (in seconds) for checking torrent and H@H download status.
  # Default: 10.0
  download_progress_checker_cycle_timer: 10.0

  # The global ban filters (banned tags, uploaders and search queries) are set on the Ban filters page
  # (/ban-filters/) and kept in the database. The old banned_tags, banned_uploaders and banned_search_queries
  # keys are only read once, to import them.

  # Automatically mark all newly added galleries as public (visible to anonymous visitors).
  # Default: false
  add_as_public: false

  # Automatically generate review marks in the Mark system when adding an archive similar to an existing one.
  # Default: false
  mark_similar_new_archives: false

  # Let logged-in users read archives that aren't extracted in the image viewer (/new-image-viewer/): each page is
  # read from the zip when it's requested. The image viewer and the API it uses need a login.
  # Default: false
  viewer_read_from_zip: false

  # Replace the zip/cbz files nested inside newly added archives with folders, so their pages can be read
  # directly. The file is only rewritten when every page comes out identical and in the same order.
  # Default: true
  flatten_nested_zips: true

  # Number of worker processes in the process pool for CPU-bound tasks
  # (pHash calculation, image resizing, zip CRC recalculation).
  # 0 auto-selects half of available CPU cores.
  # Default: 0
  process_pool_workers: 0

  # Automatically correlate perceptual hash tags across similar archives.
  # Default: false
  auto_match_phash_tags_archives: false

  # When the similarity marks of an archive list another archive, also add this archive to the other archive's mark
  # of the same kind (same CRC32, file info or title, shared SHA1 or pHash pages), and remove it when it's no longer
  # found. Binned archives don't get new marks.
  # Default: false
  reciprocal_similarity_marks: false

  # Default publisher name applied when creating new wanted gallery entries.
  # Default: ''
  default_wanted_publisher: ''

  # Default categories selected when generating or parsing wanted galleries.
  # Default: ['Doujinshi', 'Artist CG']
  default_wanted_categories:
    - Doujinshi
    - Artist CG

  # Upstream providers queried for wanted galleries.
  # Default: ['panda']
  default_wanted_providers:
    - panda

  # Create review marks for archives when metadata updates invalidate a previously accepted WantedGallery.
  # Default: false
  recheck_wanted_on_update: false

  # Maximum width (in pixels) for vertical portrait pages during reduced/resized extraction.
  # Default: 900
  vertical_image_max_width: 900

  # Maximum width (in pixels) for horizontal landscape pages during reduced/resized extraction.
  # Default: 1500
  horizontal_image_max_width: 1500

  # Minimum logging level sent to rotating log files ('DEBUG', 'INFO', 'WARNING', 'ERROR').
  # Default: INFO
  force_log_level: INFO

  # Minimum logging level written to the database ServerLog table.
  # Raise to WARNING on high-volume crawler instances if you want fewer database log rows while retaining INFO in the file log.
  # Default: INFO
  sql_log_level: INFO

  # Disable writing application logs to the database ServerLog table.
  # Default: false
  disable_sql_log: false

  # Number of buffered log records that triggers an immediate batched database insert.
  # Default: 50
  sql_log_batch_size: 50

  # Maximum interval in milliseconds before flushing buffered log records to the database.
  # Default: 250
  sql_log_flush_interval_ms: 250

  # Maximum number of log records buffered in memory before dropping excess entries.
  # Default: 5000
  sql_log_max_queue_size: 5000

  # When false (default), log batch inserts use PostgreSQL SET LOCAL synchronous_commit = off to reduce WAL fsync overhead.
  # Default: false
  sql_log_synchronous_commit: false

  # Maximum age before auto-removing completed torrents from the torrent client (0 keeps indefinitely).
  # Default: 0
  max_torrent_lifespan: 0

  # Time unit for max_torrent_lifespan ('minutes', 'hours', 'days', 'weeks').
  # Default: days
  max_torrent_lifespan_type: days

  # When crawling revision chains, treat non-latest/superseded gallery links as deleted.
  # Default: false
  non_current_links_as_deleted: false

  # Automatically move downloaded archives that fail integrity or size checks to the recycle bin.
  # Default: false
  recycle_failed_checks_downloads: false

  # Automatically re-enqueue failed downloads (e.g. corrupt zip, size mismatch) with an alternate downloader.
  # Default: true
  requeue_failed_downloads: true

  # Downloader or custom downloader to use when requeueing a failed download.
  # Default: panda_archive
  failed_download_downloader: panda_archive

  # Stop crawling when encountering a link seen before.
  # Default: false
  stop_on_seen_links: false

# ------------------------------------------------------------------------------
# Operational Permissions ('allowed')
# Controls whether existing archives can be replaced, redownloaded, or converted.
# ------------------------------------------------------------------------------
allowed:
  # Allow overwriting existing gallery metadata with upstream data when re-crawling an already added gallery.
  # Default: false
  replace_metadata: false

  # Allow redownloading archives that have already been downloaded previously.
  # WARNING: if link_monitor is enabled, this will repeatedly redownload existing files.
  # Default: false
  redownload: false

  # For providers supporting gallery relationships, automatically fetch and download child/parent revisions.
  # Default: false
  auto_download_nested: false

  # Allow retrying downloads for galleries previously marked with a failed download status.
  # Default: false
  retry_failed: false

  # After finding an upstream non-match, attempt matching against local database archives immediately.
  # Default: false
  internal_matches_for_non_matches: false

  # Automatically transform RAR (.rar) and 7-Zip (.7z) archives into standard ZIP files upon completion.
  # Default: true
  convert_others_to_zip: true

  # Mark parent/historical links as deleted when newer revisions exist.
  # Default: false
  non_current_links_as_deleted: false

# ------------------------------------------------------------------------------
# External Image Cloning Tool
# Optional command-line tool executed on pages when using the clone-plus feature.
# ------------------------------------------------------------------------------
cloning_image_tool:
  # Enable external image tool execution.
  # Default: false
  enable: false

  # Display name of the tool (e.g. 'optipng', 'waifu2x').
  # Default: ''
  name: ''

  # Executable command path. Supports '{input}' and '{output}' runtime template placeholders.
  # Default: ''
  executable_path: ''

  # Description of the tool's purpose.
  # Default: ''
  description: ''

  # File glob patterns to pass to the tool.
  # Default: ['*.png']
  file_filters:
    - '*.png'

  # Additional CLI arguments passed to the executable.
  # Default: []
  extra_arguments: []

# ------------------------------------------------------------------------------
# External Archive Analysis Tools (/archive-analysis/)
# Optional command-line analyzers run per archive in background workers to detect
# bloated containers, over-saved JPEGs, fake PNGs, or upscaled images.
# Each tool prints a single JSON verdict object to stdout.
# ------------------------------------------------------------------------------
archive_analysis:
  # Enable the /archive-analysis/ external analyzer integration.
  # Default: false
  enable: false

  # Key of the default tool pre-selected in the UI (must match a key under 'tools').
  # Default: ''
  default_tool: ''

  # Archives an analysis run checks at the same time, each with its own analyzer process
  # (the bundled analyzer uses one core and a few hundred MB each).
  # Default: 4
  parallel_archives: 4

  # Named external analysis tools. Example:
  # tools:
  #   bloat_analyzer:
  #     enable: true
  #     name: 'Bloat & Upscale Analyzer'
  #     description: 'Checks PNG/JPEG encoding bloat, fake PNGs, 16-bit RGBA waste, and classical upscaling (resdet).'
  #     executable_path: 'python3 scripts/archive_bloat_analyzer.py {archive}'
  #     extra_arguments: ['--samples', '6']
  #     timeout: 120
  #     default_mark_reason: 'bloated_archive'
  #     default_priority: 2.0
  #     clear_mark_on_pass: false
  # Default: {}
  tools: {}

# ------------------------------------------------------------------------------
# External Archive Recreation / Optimization Tools
# Rewrite archives flagged by archive_analysis (e.g. RGB PNG on grayscale pages ->
# 8-bit grayscale PNG, over-saved JPEG -> JPEG Q90), from /archive-analysis/ results,
# the archive manager, or automatically when new archives are ingested.
# Every new file is checked page by page against the original before it's used.
# ------------------------------------------------------------------------------
archive_recreation:
  # Enable archive recreation from /archive-analysis/ results and the archive manager.
  # Default: false
  enable: false

  # Key of the default recreation tool (must match a key under 'tools').
  # Default: ''
  default_tool: ''

  # Named external recreation tools. Example:
  # tools:
  #   recreator:
  #     enable: true
  #     name: 'Archive Recreator'
  #     description: 'Bundled Pillow based recreator (PNG-L, WebP, JPEG, downscale).'
  #     executable_path: 'python3 scripts/archive_recreator.py {input_archive} {output_archive} --analysis {analysis_json} --action {action}'
  #     extra_arguments: []
  #     timeout: 1800
  #     actions: []
  # Default: {}
  tools: {}

  # Largest pHash distance accepted between an original page and its re-encoded page.
  # Default: 6
  max_phash_distance: 6

  # A re-encoded page whose pHash distance is larger still passes with at least this PSNR (dB)
  # against the original. pHash is unstable on pages with little structure (gradients, noise).
  # Default: 30.0
  min_psnr: 30.0

  # Discard the new file unless it is at least this much smaller (percent of the original file).
  # Default: 5.0
  min_savings_pct: 5.0

  # Recreated archives start as a private copy for review (the original stays) instead of
  # replacing the original right away.
  # Default: true
  review_by_default: true

  # Analyze new archives when they are ingested (uploads, finished downloads, folder crawls) and
  # optimize their file in place: same archive, the original file is deleted. Runs in the
  # background workers after the download checks (size, SHA1) are done.
  ingest:
    # Default: false
    enable: false

    # archive_analysis tool to run (defaults to archive_analysis.default_tool).
    # Default: ''
    analysis_tool: ''

    # archive_recreation tool to run (defaults to archive_recreation.default_tool).
    # Default: ''
    recreation_tool: ''

    # recommended_action tokens applied automatically. Other findings are only recorded.
    # Default: ['convert_png_l', 'optimize_png']
    actions:
      - convert_png_l
      - optimize_png

    # Accept a new file whose pages aren't pixel identical to the original's.
    # Default: false
    allow_lossy: false

    # Where the new archives come from: upload, download, folder.
    # Default: ['upload', 'download', 'folder']
    sources:
      - upload
      - download
      - folder

    # Seconds to wait before optimizing a new archive.
    # Default: 60
    delay_seconds: 60

    # Write a system mark for flagged archives that weren't optimized.
    # Default: false
    write_marks: false

# ------------------------------------------------------------------------------
# Matchers & Downloaders Priorities
# Positive integers define execution order ascending (1 runs before 2).
# Negative integers disable that specific matcher or downloader.
# ------------------------------------------------------------------------------
matchers:
  panda_title: -2
  panda_cover: -1
  panda_image: -1
  chaika_hash: 1
  chaika_main_title: 2
  chaika_main_clean_title: 3
  chaika_meta_title: 4
  chaika_size: 5

downloaders:
  chaika_archive: 5
  panda_archive: 4
  panda_torrent: 3
  panda_hath: -1
  panda_info: -1

# Custom virtual downloaders combining multiple downloaders with fallback priorities.
# custom_downloaders:
#   panda_archive_then_hath:
#     - panda_archive: 1
#     - panda_hath: 2

# ------------------------------------------------------------------------------
# Auto Wanted Generator
# Automatically queries providers to create WantedGallery entries for missing works.
# The queries are the auto wanted sources, set up on /auto-wanted/ (Manage menu).
# ------------------------------------------------------------------------------
auto_wanted:
  # Enable the auto-wanted generator background scheduler.
  # Default: true
  enable: true

  # Start the auto-wanted scheduler upon worker runner startup.
  # Default: false
  startup: false

  # How often (in hours) the auto wanted sources without their own frequency run.
  # The scheduler checks which sources are due at least every 15 minutes.
  # Default: 4.0
  cycle_timer: 4.0

  # Deprecated: the active auto wanted sources run. Only used when importing the old provider attribute
  # queries (wanted_params_<query>_<name>), which are active when their provider is listed here.
  # Default: []
  providers: []

  # Default unwanted title of new auto wanted sources, added to the wanted galleries they create.
  # Default: '[Chinese]'
  unwanted_title: '[Chinese]'

  # Treat unwanted_title as a regular expression.
  # Default: false
  regexp_unwanted_title: false

  # Case-insensitive matching for unwanted_title regex.
  # Default: false
  regexp_unwanted_title_icase: false

# ------------------------------------------------------------------------------
# Notifications
# Delivery of the notifications users set up on their profile (Profile >
# Notifications): Pushover, webhooks (JSON) and email.
# Notifications are queued and sent by the `notification_dispatcher`
# scheduler of the worker process.
# The old global `pushover:` section is deprecated: on upgrade it's imported as
# a Pushover channel of the first superuser.
# ------------------------------------------------------------------------------
notifications:
  # Enable notifications. When disabled, nothing is queued and the dispatcher
  # scheduler doesn't start.
  # Default: true
  enable: true

  # Seconds between runs of the dispatcher that sends the queued notifications.
  # Default: 15.0
  dispatch_interval_seconds: 15.0

  # Timeout in seconds for each request to a notification service.
  # Default: 15.0
  request_timeout: 15.0

  # Attempts to send a notification before it's marked as failed.
  # Retries back off exponentially (1 minute, 2, 4... up to 1 hour).
  # Default: 5
  max_attempts: 5

  # Hours a notification about an archive waits for the archive download to
  # finish (torrents, queued downloads, transfers). After that it's cancelled.
  # Default: 168.0
  wait_for_archive_hours: 168.0

  # Days the sent, failed and cancelled notifications are kept.
  # Default: 30
  history_days: 30

  # Operational notifications (failed tasks, provider bans, scheduler errors,
  # new submissions) about the same thing are sent to a channel at most once per
  # this many minutes. What happens in between is sent together at the end.
  # 0: no cooldown.
  # Default: 60.0
  operational_cooldown_minutes: 60.0

  # Pushover application API token used by the Pushover channels that don't
  # set their own, so users only need their user key.
  pushover_app_token: ''

  # Don't let webhook channels reach loopback, private, link-local (cloud
  # metadata such as 169.254.169.254), shared (CGNAT), multicast or other
  # non-public addresses, except the hosts in webhook_allowed_hosts. Turn it on
  # when users other than the operator can create webhooks
  # (viewer.use_webhook_notifications).
  # Default: false
  webhook_block_private_addresses: false

  # Hosts webhooks may reach even when webhook_block_private_addresses is on:
  # a host name (homeassistant.lan), every subdomain of a domain
  # (*.example.lan), an IP address or a CIDR network (192.168.1.0/24).
  # Default: []
  webhook_allowed_hosts: []

# ------------------------------------------------------------------------------
# Backlog Search
# Searching providers for a wanted gallery or a release series issue.
# ------------------------------------------------------------------------------
backlog_search:
  # The backlog sources (search URLs) are set on the Backlog sources page (/backlog-sources/) and kept in
  # the database. The old 'urls' key is only read once, to import them.

  # Default for the "Add non-current galleries as deleted" option of a wanted gallery's backlog search,
  # which can be changed on each run. Galleries replaced by a newer version are then only added as
  # deleted (no archive), instead of being downloaded. If null, uses the global non_current_links_as_deleted.
  # Default: null
  non_current_links_as_deleted: null

# ------------------------------------------------------------------------------
# Email Alerts (Mail Logging)
# SMTP error alerts and submission notifications.
# ------------------------------------------------------------------------------
mail_logging:
  # Enable email error notifications.
  # Default: false
  enable: false

  # SMTP server host and optional port (e.g. 'smtp.example.com:587').
  mailhost: ''

  # Sender email address.
  from: ''

  # Recipient email address for system alerts.
  to: ''

  # Subject line for error emails.
  # Default: 'Panda Backup Error'
  subject: 'Panda Backup Error'

  # SMTP authentication username.
  username: ''

  # SMTP authentication password.
  password: ''

# ------------------------------------------------------------------------------
# Elasticsearch 8.x Integration
# Full-text archive search, autocomplete, and title similarity matching.
# ------------------------------------------------------------------------------
elasticsearch:
  # Enable Elasticsearch search integration.
  # Default: false
  enable: false

  # Enable dedicated similarity matching index.
  # Default: false
  enable_match: false

  # Elasticsearch cluster HTTP base URL.
  # Default: 'http://localhost:9200/'
  url: "http://localhost:9200/"

  # Maximum result window limit for deep pagination (index.max_result_window).
  # Default: 10000
  max_result_window: 10000

  # Automatically force index refresh after indexing archives (leave false in production).
  # Default: false
  auto_refresh: false

  # Automatically force index refresh after indexing upstream galleries.
  # Default: false
  auto_refresh_gallery: false

  # Main Elasticsearch index name for local archives.
  # Default: 'viewer'
  index_name: viewer

  # Elasticsearch index name for upstream gallery metadata.
  # Default: 'viewer_gallery'
  gallery_index_name: viewer_gallery

  # Elasticsearch index name for fast title similarity matching.
  # Default: 'viewer_match'
  match_index_name: viewer_match

  # Only index public archives and galleries. Not needed to hide private items: the search pages, the Explorer and
  # the search API only show public items to anonymous users. Only turn it on when something else reads the index
  # directly.
  # Default: false
  only_index_public: false

  # Enable the content index (page transcripts, speech bubbles and contextual metrics from
  # manga-extractor) and the Content Search page. Archives are indexed when their contextual
  # info is extracted; fill it for existing ones with: manage.py push_to_index -rc -pc
  # Default: false
  enable_content: false

  # Elasticsearch index name for archive and page contents (manga-extractor data).
  # Default: 'viewer_content'
  content_index_name: viewer_content

  # Request timeout (in seconds) for Elasticsearch queries.
  # Default: 20
  timeout: 20

  # Optional index.number_of_replicas applied when creating/recreating indices.
  # Leave null for Elasticsearch's default (1); set 0 on single-node clusters so recreated indices stay green.
  # Default: null
  number_of_replicas: null

# ------------------------------------------------------------------------------
# External Downloader (gallery-dl)
# External downloader integration for expanded site support.
# ------------------------------------------------------------------------------
gallery_dl:
  # gallery-dl binary name.
  # Default: 'gallery-dl'
  executable_name: gallery-dl

  # Custom path to gallery-dl binary (leave blank to resolve from system PATH).
  # Default: ''
  executable_path: ''

  # Path to gallery-dl configuration file (JSON/YAML).
  # Default: ''
  config_file: ''

  # Additional CLI arguments passed to gallery-dl.
  # Default: ''
  extra_arguments: ''

# ------------------------------------------------------------------------------
# Metadata Auto-Updater
# Periodically queries upstream providers to update tags, ratings, and titles.
# When each provider's galleries are updated (by gallery age) is set up on
# /auto-updater/ (Manage menu): a schedule per provider.
# ------------------------------------------------------------------------------
autoupdater:
  # Enable the auto updater scheduler (runs the active schedules).
  # Default: false
  enable: false

  # Start the autoupdater on worker runner launch.
  # Default: false
  startup: false

  # Deprecated: only used to import the old configuration as schedules on /auto-updater/.
  # Providers that were updated.
  # Default: ['panda']
  providers:
    - panda

  # Deprecated (import only): days between the old updater's runs.
  # Default: 2.0
  cycle_timer: 2.0

  # Deprecated (import only): the old updater updated the galleries posted up to
  # cycle_timer + buffer_back days ago.
  # Default: 8
  buffer_back: 8

  # Deprecated (import only): and at least buffer_after days ago.
  # Default: 0
  buffer_after: 0

# ------------------------------------------------------------------------------
# Matching Parameters
# Settings for matching local archives against upstream provider galleries.
# ------------------------------------------------------------------------------
match_params:
  # Re-evaluate archives that already have a match entry if their current match type is in rematch_file_list.
  # Default: false
  rematch_file: false

  # List of match_types eligible for rematching.
  # Default: ['non-match']
  rematch_file_list:
    - non-match

  # Recompute CRC32 checksums for local archives during matching.
  # Default: false
  rehash_files: false

  # If an archive with the same CRC32 checksum is found, copy its matching metadata directly.
  # Default: true
  copy_match_file: true

# ------------------------------------------------------------------------------
# Filesystem Storage Locations
# Absolute directories for media/static files and relative subfolders for downloads.
# ------------------------------------------------------------------------------
locations:
  # Absolute filesystem directory where media (archives, extracted pages, covers) is stored.
  # If left empty, MEDIA_ROOT defaults to '' unless specified via environment variable.
  # Default: ''
  media_root: ''

  # Absolute filesystem directory where Django collects static files.
  # If left empty, Django automatically defaults to '<BASE_DIR>/static/'.
  # Default: ''
  static_root: ''

  # Folder with static files that replace the bundled ones at the same path (favicon.ico, favicon-32.png,
  # css/...), picked up by collectstatic. If left empty, '<config_dir>/static_overrides/' is used when it exists.
  # Default: ''
  static_overrides_dir: ''

  # Relative subdirectory under media_root where direct archive HTTP downloads are stored.
  # Default: galleries/archive_dls
  archive_dl_folder: galleries/archive_dls

  # Relative subdirectory under media_root where completed torrent downloads are placed.
  # Default: galleries/torrent_dls
  torrent_dl_folder: galleries/torrent_dls

  # Custom absolute path for the application log file. If blank or commented, defaults to '<config_dir>/viewer.log'.
  # log_location: /home/panda/crawler.log

# ------------------------------------------------------------------------------
# Database Settings
# Connection parameters for PostgreSQL.
# ------------------------------------------------------------------------------
database:
  # PostgreSQL backend credentials (used when db_engine is 'postgresql')
  postgresql_name: pandaweb
  postgresql_user: pandaadmin
  postgresql_password: pandaadmin
  postgresql_host: localhost
  postgresql_port: '5432'

  # Maximum age (in seconds) of persistent database connections for web requests.
  # Set to 0 to close connection at the end of each request, or null for unlimited.
  # Default: 600
  conn_max_age: 600

  # Override connection max age (in seconds) for long-running background workers.
  # If null, falls back to conn_max_age.
  # Default: null
  worker_conn_max_age: null

  # Check if connection is usable before reusing an existing connection.
  # Default: true
  conn_health_checks: true

  # Enable Django 5+ native connection pooling (via psycopg_pool).
  # When true, CONN_MAX_AGE is automatically forced to 0 as required by Django.
  # Default: false
  pooling: false

  # Minimum number of database connections maintained in the pool when pooling is enabled.
  # Default: 4
  pool_min_size: 4

  # Maximum number of database connections in the pool when pooling is enabled (null for backend default).
  # Default: 10
  pool_max_size: 10

  # Timeout (in seconds) waiting for an available connection from the pool.
  # Default: 30.0
  pool_timeout: 30.0

  # Maximum lifetime (in seconds) for a pooled connection before replacement (null for unlimited).
  # Default: null
  pool_max_lifetime: null

  # Idle timeout (in seconds) before closing idle connections above pool_min_size.
  # Default: 600.0
  pool_max_idle: 600.0

  # PostgreSQL statement_timeout (in milliseconds) for web requests (0 or null to disable).
  # Cancels runaway queries before reverse-proxy timeouts leave orphaned DB backends.
  # Default: 30000
  statement_timeout: 30000

  # Optional PostgreSQL statement_timeout (in milliseconds) for background worker processes.
  # Set to 0 or null for unlimited.
  # Default: null
  worker_statement_timeout: null

# ------------------------------------------------------------------------------
# Torrent Client Integration
# Connection settings for Transmission or qBittorrent WebUI.
# ------------------------------------------------------------------------------
torrent:
  # Torrent client engine: 'transmission' or 'qbittorrent'.
  # Default: transmission
  client: transmission

  # WebUI / RPC authentication username.
  # Default: panda
  user: panda

  # WebUI / RPC authentication password.
  # Default: panda
  pass: panda

  # RPC endpoint URL (Transmission: 'http://localhost/transmission/rpc', qBittorrent: 'http://localhost:8080/').
  # Default: 'http://localhost/transmission/rpc'
  address: "http://localhost/transmission/rpc"

  # WebUI / RPC port.
  # Default: 9091
  port: 9091

  # Directory path where the torrent client saves completed downloads.
  # Default: /home/panda/downloads/torrents
  download_dir: /home/panda/downloads/torrents

  # Skip SSL/TLS certificate validation (useful for self-signed certificates).
  # Default: false
  no_certificate_check: false

# ------------------------------------------------------------------------------
# Remote FTPS / SFTP Configuration
# Used when download_handler is 'remote' to transfer files from a seedbox.
# Check the connections with: python manage.py check_remote_connections [--ftps] [names...]
# ------------------------------------------------------------------------------
ftps:
  # Transfer protocol: 'ftps' (FTP over explicit TLS) or 'sftp' (SSH file transfer).
  # Default: ftps
  protocol: ftps

  # Authentication username.
  user: panda

  # Authentication password. For SFTP it can be left empty when using key_filename;
  # with neither set, the SSH agent and the keys in ~/.ssh are tried.
  passwd: panda

  # Server address (hostname or IP), optionally as 'host:port'.
  address: remote.server.com

  # Server port. If not set, uses the port in 'address', or 21 (FTPS) / 22 (SFTP).
  # port: 22

  # Directory on the remote server where completed torrent downloads are located.
  # An ftp_configs entry can set its own, otherwise it uses this one.
  remote_torrent_dir: /home/pandaremote/downloads/torrent

  # Optional local network interface IP to bind to when opening remote connections.
  # bind_host: 192.168.1.200

  # Optional local port to bind to when opening remote connections (0 for ephemeral).
  # bind_port: 0

  # FTPS: skip SSL/TLS certificate verification on the remote server.
  # SFTP: accept the server's SSH host key without checking it against known_hosts.
  # Default: false
  no_certificate_check: false

  # SFTP only: private key file used for authentication, and its passphrase if encrypted.
  # key_filename: /home/panda/.ssh/id_ed25519
  # key_passphrase: ''

  # SFTP only: known_hosts file holding the server's host key (loaded besides ~/.ssh/known_hosts).
  # Create it with e.g.: ssh-keyscan -p 22 remote.server.com > /home/panda/.ssh/seedbox_known_hosts
  # known_hosts_file: /home/panda/.ssh/seedbox_known_hosts

# Optional named connection configs, referenced by general.download_ftp_torrent / download_ftp_hath,
# to use a different server (or protocol) for torrents and H@H. Each entry takes the same keys as 'ftps'.
# ftp_configs:
#   seedbox_sftp:
#     protocol: sftp
#     address: seedbox.example.com
#     user: panda
#     key_filename: /home/panda/.ssh/id_ed25519
#     known_hosts_file: /home/panda/.ssh/seedbox_known_hosts
#     remote_torrent_dir: /home/panda/downloads/torrent

# ------------------------------------------------------------------------------
# Web Server Configuration
# WSGI web server hosting options for Gunicorn (Unix/production) or Waitress (Windows).
# ------------------------------------------------------------------------------
webserver:
  # WSGI server engine: 'gunicorn' (default on Unix, recommended for production) or 'waitress' (Windows fallback).
  # Default: gunicorn
  backend: gunicorn

  # IP address for the web server to listen on ('127.0.0.1' for proxy, '0.0.0.0' for all interfaces).
  # Default: 0.0.0.0
  bind_address: 0.0.0.0

  # TCP listening port.
  # Default: 8090
  bind_port: 8090

  # UNIX domain socket file path to bind to instead of a TCP port (e.g. '/tmp/panda.sock').
  # Default: null
  socket_file: null

  # Enable direct HTTPS/SSL termination in the web server (Gunicorn only).
  # Default: false
  enable_ssl: false

  # Path to SSL certificate (.crt or .pem file), required if enable_ssl is true.
  ssl_certificate: /home/panda/certs/panda.crt

  # Path to SSL private key (.key file), required if enable_ssl is true.
  ssl_private_key: /home/panda/certs/panda.key

  # Write HTTP access logs to file.
  # Default: false
  write_access_log: false

  # Output web server logs to console stdout.
  # Default: false
  log_to_screen: false

  # Reload the web server when Python source file modifications are detected (Gunicorn only; for development).
  # Default: false
  auto_reload: false

  # Socket listen backlog queue size for incoming TCP connections.
  # Default: 5
  socket_queue_size: 5

  # Number of worker processes (Gunicorn only).
  # Default: 4
  workers: 4

  # Number of worker threads per process (Gunicorn), or worker thread count (Waitress; defaults to 4 when left at 1).
  # Default: 1
  threads: 1

  # Worker/channel timeout in seconds before restarting unresponsive workers or closing idle channels.
  # Default: 60
  timeout: 60

  # HTTP keep-alive timeout in seconds (Gunicorn only). Matches Nginx default keepalive_timeout (65s)
  # to avoid upstream Broken pipe / Connection reset by peer errors when Nginx upstream keepalive is enabled.
  # Default: 65
  keepalive: 65

# ------------------------------------------------------------------------------
# URL Routing, Reverse Proxy & Security Headers
# ------------------------------------------------------------------------------
urls:
  # Base URL prefix for serving user media and archives.
  # Default: /media/
  media_url: /media/

  # Base URL prefix for serving static CSS and JavaScript assets.
  # Default: /static/
  static_url: /static/

  # Custom root URL prefix for the viewer web application.
  # Default: ''
  viewer_main_url: ''

  # Set to true if running behind a reverse proxy (Nginx, Traefik, Caddy) to fix absolute URL generation
  # and enable X-Accel-Redirect file/image serving.
  # Default: false
  behind_proxy: false

  # Enable the /submit URL for unauthenticated public visitors to submit gallery URLs.
  # Default: false
  enable_public_submit: false

  # Enable public access to the global repository statistics page.
  # Default: false
  enable_public_stats: false

  # Enable public display of similarity marks on archive detail pages.
  # Default: false
  enable_public_marks: false

  # Mark reason identifiers visible to public viewers when enable_public_marks is true.
  # Default: ['images_sha1_similarity', 'images_phash_similarity']
  public_mark_reasons:
    - images_sha1_similarity
    - images_phash_similarity

  # Base URL of an external CDN or media server used to offload heavy archive downloads.
  # Default: ''
  external_media_server: ''

  # Direct primary download links to the external media server URL instead of the local server.
  # Default: false
  external_as_main_download: false

  # Canonical public-facing URL (scheme + domain) used to construct absolute URLs in background tasks.
  # Default: ''
  main_webserver_url: ''

  # Name of this site, shown in notifications and admin report emails to tell instances apart.
  # Empty: the host of main_webserver_url.
  # Default: ''
  site_name: ''

  # Route standard search queries directly to Elasticsearch endpoints.
  # Default: false
  elasticsearch_as_main_urls: false

  # Elasticsearch archive query endpoint name.
  # Default: es-index
  elasticsearch_archive_url: es-index

  # Elasticsearch upstream gallery query endpoint name.
  # Default: es-gallery-index
  elasticsearch_gallery_url: es-gallery-index

  # List of allowed origin domains for Cross-Origin Resource Sharing (CORS).
  # Default: []
  cors_allowed_origins: []

  # Allow all origins to access API endpoints (Access-Control-Allow-Origin: *).
  # Default: false
  cors_allow_all_origins: false

# ------------------------------------------------------------------------------
# Monitored Links Subsystem
# Controls background polling workers tracking new additions on subscribed URLs.
# ------------------------------------------------------------------------------
monitored_links:
  # Enable the monitored links polling worker.
  # Default: false
  enable: false

# ------------------------------------------------------------------------------
# Database Retention and Pruning Subsystem
# Configurable retention horizons (in days) and automated periodic pruning.
# ------------------------------------------------------------------------------
retention:
  # Enable automatic periodic database pruning scheduler.
  # Default: false
  enabled: false

  # Interval (in hours) between automatic prune runs when enabled.
  # Default: 24.0 (runs once every 24 hours)
  schedule_interval_hours: 24.0

  # Days to retain finished, failed, or cancelled background tasks (TaskQueue).
  # 0 to disable pruning for this entity. Default: 30
  task_queue_days: 30

  # Days to retain completed or failed download events (DownloadEvent).
  # 0 to disable pruning for this entity. Default: 30
  download_event_days: 30

  # Days to retain user and system activity event logs (EventLog).
  # 0 to disable pruning for this entity. Default: 90
  event_log_days: 90

  # Days to retain server application status logs (StatusLog).
  # 0 to disable pruning for this entity. Default: 30
  status_log_days: 30

  # Days to retain crawler processed URLs history (ProcessedLinks).
  # 0 to disable pruning for this entity. Default: 180
  processed_links_days: 180

  # Days to retain Gallery/Archive change log entries (recorded field and tag changes).
  # Only real changes are stored, so keeping them is cheap.
  # 0 to disable pruning for this entity (keep them forever). Default: 0
  history_days: 0

  # Days to retain reading sessions recorded by the image viewer (reading_history).
  # The per-page totals are kept: there's one row per page read.
  # 0 to disable pruning for this entity (keep them forever). Default: 0
  reading_history_days: 0

  # Days past expiry to retain expired Django sessions (django_session).
  # 0 to disable pruning for this entity. Default: 1
  session_days: 1

  # Maximum rows deleted per batch transaction to avoid database locks.
  # Default: 5000
  chunk_size: 5000

# ------------------------------------------------------------------------------
# Admin Report Emails
# Scheduler that emails the admin report (/admin-report/) to staff users who
# enabled it in their own report settings, each on their own schedule.
# Needs mail_logging to be enabled and configured.
# ------------------------------------------------------------------------------
admin_report:
  # Enable the scheduler that sends the admin report emails.
  # Default: false
  enable: false

  # Minutes between checks for reports that are due. A report is sent at most
  # this long after its scheduled time.
  # Default: 15.0
  check_interval_minutes: 15.0

# ------------------------------------------------------------------------------
# Reading History
# The image viewer (/new-image-viewer/) records what logged-in users read:
# reading sessions (when, how long, the sequence of pages) and how many times
# and how long each page was viewed. Each user turns it on in their profile,
# and can pause it in the viewer. Image requests and the other archive pages
# are never recorded. Anonymous visitors are never recorded.
# ------------------------------------------------------------------------------
reading_history:
  # Let users record their reading history (off for everyone when false).
  # Default: false
  enable: false

  # Seconds a page must be on screen to count as viewed.
  # Default: 1.5
  min_view_seconds: 1.5

  # Longest time one view of a page can add (a viewer left open on a page).
  # Default: 300.0
  max_view_seconds: 300.0

  # Minutes without reading an archive after which reading it again starts a
  # new session.
  # Default: 30.0
  session_gap_minutes: 30.0

  # Most page views kept in a session's page sequence. Later views still count
  # in the totals.
  # Default: 5000
  max_session_views: 5000

# ------------------------------------------------------------------------------
# Archive Cold Storage (S3-compatible Object Storage)
# Offload rarely downloaded archives to a private bucket (OVH Object Storage,
# Backblaze B2, MinIO...) with `manage.py archive_cold_storage offload`.
# Downloads of offloaded archives are redirected to short-lived presigned URLs.
# Mount the bucket read-only at MEDIA_ROOT/<local_prefix> (rclone mount,
# mountpoint-s3) to keep extraction, hashing and the other file tools working.
# ------------------------------------------------------------------------------
cold_storage:
  # Enable offloading/restoring and presigned downloads of offloaded archives.
  # Default: false
  enable: false

  # S3 endpoint URL, e.g. https://s3.gra.io.cloud.ovh.net
  # Default: ''
  endpoint_url: ''

  # Region used to sign requests (e.g. 'gra' for OVH GRA).
  # Default: us-east-1
  region: us-east-1

  # Private bucket that holds the offloaded archives.
  # Default: ''
  bucket: ''

  # Credentials (or env COLD_STORAGE_ACCESS_KEY_ID / COLD_STORAGE_SECRET_ACCESS_KEY).
  # Default: ''
  access_key_id: ''
  secret_access_key: ''

  # 'path' (https://endpoint/bucket/key) or 'virtual' (https://bucket.endpoint/key).
  # Default: path
  addressing_style: path

  # Prefix of the object keys inside the bucket, e.g. 'archives/'.
  # Default: ''
  key_prefix: ''

  # Path under MEDIA_ROOT that offloaded archive names are moved under. It
  # identifies offloaded archives: don't change it once archives were offloaded.
  # Default: galleries/cold
  local_prefix: galleries/cold

  # Redirect downloads of offloaded archives to presigned bucket URLs. When
  # false they go through X-Accel-Redirect, which needs the bucket mounted.
  # Default: true
  redirect_downloads: true

  # Seconds a presigned download URL stays valid (max 604800, 7 days).
  # Default: 21600
  presigned_url_expiry: 21600

  # Multipart upload part size in MiB.
  # Default: 64
  part_size_mb: 64

  # Timeout in seconds for each request to the bucket.
  # Default: 120.0
  timeout: 120.0

# ------------------------------------------------------------------------------
# Contextual Extractor (manga-extractor Integration)
# External REST API integration for extracting page and archive metrics
# (panels, speech bubbles, dialogue density, OCR transcripts, spreads, color).
# ------------------------------------------------------------------------------
manga_extractor:
  # Enable integration with the external manga-extractor service.
  # Default: false
  enable: false

  # Base URL of the manga-extractor HTTP server.
  # Default: 'http://localhost:8000'
  url: "http://localhost:8000"

  # Optional authentication token / password required by the manga-extractor service.
  # When configured, requests will include 'Authorization: Bearer <auth_token>'.
  # Default: ''
  auth_token: ""

  # Automatically enqueue contextual extraction when a new archive is ingested.
  # Default: false
  run_on_new_archive: false

  # Maximum time (in seconds) to wait for a manga-extractor job to finish.
  # Default: 600.0
  timeout: 600.0

  # Polling interval (in seconds) when checking job status.
  # Default: 2.0
  poll_interval: 2.0

  # Default profile name triggered by the main "Extract Context" button.
  # Default: default
  default_profile: default

  # Profile name to use when extraction runs automatically in the background (e.g. on new archive ingestion).
  # Default: default
  background_profile: default

  # Named configuration profiles for request parameters and storage rules.
  # Define one or more profiles. The default profile is triggered by the main button,
  # and all configured profiles appear as options in the dropdown next to the button.
  profiles:
    default:
      name: "Default (Full)"
      description: "Full contextual extraction including speech bubbles, panel layout, and OCR transcript."
      request_config:
        # Extraction preset ('quick', 'layout', 'stats', 'full').
        # Default: full
        preset: full

        # Optional explicit feature list overriding preset (leave empty to use preset).
        # Default: []
        features: []

        # Language hint for OCR ('auto' derives from archive language tags, or 'ja', 'en', 'zh', 'ko').
        # Default: auto
        language_hint: auto

        # Detector backend ('default' or 'comic_text_detector').
        # Default: default
        detector_backend: default

        # Optional max image dimension for OCR downscaling (null uses service default).
        # Default: null
        ocr_max_dimension: null

        # Optional CTC word-space probability threshold (0.01-0.50, default 0.04) for compressed horizontal text in vertical manga bubbles.
        # Default: null
        ocr_space_threshold: null

        # Allow manga-extractor to use its SHA-256 disk result cache.
        # Default: true
        use_cache: true

      # Controls which returned metrics are stored in ItemProperties(tag='manga-extractor').
      storage_config:
        # Store gallery/archive-level summary metrics on the Archive record.
        # Default: true
        save_archive_summary: true

        # Archive summary fields to store (use ['*'] to store all returned summary fields).
        archive_fields:
          - total_pages
          - spread_pages_count
          - color_pages_count
          - total_panels
          - total_bubbles
          - total_words
          - total_characters
          - average_bubbles_per_page
          - average_dialogue_density
          - estimated_reading_time_minutes

        # Store per-page extraction metrics on each Image record.
        # Default: true
        save_image_results: true

        # Image result fields to store (supports dot-paths or ['*'] for all fields).
        image_fields:
          - is_spread
          - spread_confidence
          - color_type
          - visual_density
          - panel_count
          - panel_layout
          - bubble_count
          - dialogue_density
          - word_count
          - char_count
          - transcript
          - bubble_transcripts
          - japanese_metrics.kanji_count
          - japanese_metrics.hiragana_count
          - japanese_metrics.katakana_count
          - japanese_metrics.kanji_ratio
          - japanese_metrics.estimated_jlpt_level
          # Speech bubble boxes (with their text) and the page size they refer to: lets Content Search
          # point at the matching bubble on the page.
          - bubbles
          - width
          - height

        # Prune previously stored 'manga-extractor' fields removed from the above lists on re-extraction.
        # Default: true
        prune_removed_fields: true

# ------------------------------------------------------------------------------
# Per-Provider Settings
# Individual configurations, credentials, API limits, and directories per provider.
# All provider settings must be nested under the 'providers' key.
# ------------------------------------------------------------------------------
providers:

  # E-Hentai & ExHentai ('panda')
  panda:
    general:
      # Compare GP cost between H@H and direct archive downloads, proceeding only if the current method has the lowest or equal cost.
      # Default: false
      proceed_with_download_if_lowest_cost: false

      # Maximum page number to crawl when browsing gallery listings.
      # Default: 5
      stop_page_number: 5

      # Stop processing when encountering a link seen before.
      # Default: false
      stop_on_seen_links: false

      # Accepted categories reported by upstream RSS. Unmatched categories are ignored.
      # Possible categories: Doujinshi, Manga, Artist CG Sets, Game CG Sets, Western, Image Sets, Non-H, Cosplay, Asian Porn, Misc, Private
      accepted_rss_categories:
        - [Doujinshi]
        - [Manga]
        - [Artist CG Sets]
        - [Game CG Sets]
        - [Image Sets]
        - [Non-H]
        - [Cosplay]
        - [Asian Porn]
        - [Misc]
        - [Private]

      # Use ExHentai instead of E-Hentai for region-blocked/fjord galleries.
      # Default: false
      use_ex_for_fjord: false

      # Automatically crawl and download newer versions when crawling gallery chains.
      # Default: false
      auto_process_newer: false

      # Automatically download the first original version in a gallery revision chain.
      # Default: false
      auto_process_first: false

      # Automatically download the direct parent gallery.
      # Default: false
      auto_process_parent: false

      # Create review marks linking discovered parent and child gallery relationships.
      # Default: false
      mark_relationships: false

      # Verify downloaded files against provider file lists upon completion.
      # Default: false
      confirm_files_after_download: false

      # Maximum Gallery Points (GP) allowable for an archive download (0 = free only; null = disabled).
      # Default: null
      maximum_gp_cost_for_dls: null

      # Maximum GP per Megabyte ratio allowable for downloads (null = disabled).
      # Default: null
      maximum_gp_mb_ratio_for_dls: null

    locations:
      # Relative location under media_root where H@H downloads will be stored.
      # Default: galleries/hath_dls
      hath_dl_folder: galleries/hath_dls

      # Local directory where the local H@H client stores completed files (if using local handler).
      # Default: /home/panda/hh/download
      local_hath_folder: /home/panda/hh/download

      # Directory on remote FTPS server where H@H downloads are located (if using remote handler).
      # Default: /hh/download
      remote_hath_dir: /hh/download

      # Provider-specific override for direct archive download storage folder.
      # Default: '' (uses general locations.archive_dl_folder)
      archive_dl_folder: ''

      # Provider-specific override for torrent download storage folder.
      # Default: '' (uses general locations.torrent_dl_folder)
      torrent_dl_folder: ''

    # Upstream API rate limits
    api:
      # Maximum concurrent API calls (upstream recommendation: 4-5).
      # Default: 4
      concurrent_limit: 4

      # Wait time (in seconds) between API calls to prevent IP bans (upstream recommendation: 5.0+).
      # Default: 5.5
      wait_limit: 5.5

    # ExHentai authentication cookies.
    # Log in to ExHentai in your browser, copy cookies from developer tools, and paste values here.
    # 'uconfig' is necessary if you use custom display filters on every request.
    # Archive download on your account must be configured for auto-download / auto-accept.
    cookies:
      ipb_member_id: ''
      ipb_pass_hash: ''
      yay: ''
      uconfig: ''

  # FAKKU ('fakku')
  fakku:
    general:
      # Extract gallery posted date from RSS feed entries.
      # Default: false
      get_posted_date_from_feed: false

      # Query Wayback Machine (Internet Archive) for historical release dates.
      # Default: false
      get_posted_date_from_wayback: false

    # Session cookie for FAKKU. Required for accessing subscription and controversial galleries.
    cookies:
      fakku_sid: ''

  # doujinshi.org mirror ('doujinshi_mirror')
  # Metadata of the closed doujinshi.org (MugiMugi), from a doujinshi-browser server: book links, search
  # pages, title matching and auto wanted sources. Add galleries with the 'doujinshi_mirror_info' downloader.
  doujinshi_mirror:
    general:
      # Base URL of the doujinshi-browser server, e.g. https://doujinshi.example.com/.
      # Gallery links are built from it when shown, so it can change at any time. Empty disables the provider.
      # Default: ''
      url: ''

      # Wait time (in seconds) between requests. The mirror has no rate limits.
      # Default: 1
      wait_timer: 1

      # HTTPS certificate verification, available on every provider: true (Python's bundled CAs, which don't
      # include a private CA), false (don't verify), or the path to a CA bundle file with the server's CA, like
      # the system's /etc/ssl/certs/ca-certificates.crt (inside the container, if pandagallery runs in one).
      # Default: true
      ssl_verify: true

  # NHentai ('nhentai')
  nhentai:
    # Session cookie for NHentai ('sessionid'). Required for authenticated torrent downloads.
    cookies:
      sessionid: ''

    locations:
      # Provider-specific torrent download folder override.
      # Default: '' (uses general locations.torrent_dl_folder)
      torrent_dl_folder: ''

  # Chaika.moe ('chaika')
  chaika:
    general:
      # Base URL for the Chaika metadata provider.
      # Default: 'https://panda.chaika.moe'
      url: "https://panda.chaika.moe"

      # Metadata lookup endpoint URL.
      # Default: 'https://panda.chaika.moe'
      metadata_url: "https://panda.chaika.moe"

      # RSS/Atom feed URL for latest gallery additions.
      # Default: 'https://panda.chaika.moe/feed/'
      feed_url: "https://panda.chaika.moe/feed/"

      # Only create the galleries from the crawled metadata, never download their archives. For an instance that
      # keeps a metadata copy of another one: crawl its paginated search, every page is read, e.g.
      # https://other.instance/api/?gsp=&sort=create_date&asc_desc=asc&count=300 (add &include_deleted=1 for its
      # deleted galleries; needs an API token in providers.chaika.headers: Authorization: "Bearer <token>").
      # Default: false
      metadata_only: false

      # Create the galleries with their status in the crawled instance (deleted ones as deleted). Off, every new
      # gallery is created as normal.
      # Default: false
      keep_source_status: false

    locations:
      # Provider-specific archive download folder override.
      # Default: '' (uses general locations.archive_dl_folder)
      archive_dl_folder: ''

  # Mega.nz ('mega')
  mega:
    general:
      # Custom path to megatools/megadl binary.
      # Default: ''
      megadl_executable_path: ''

      # Executable name for megatools.
      # Default: megatools
      megadl_executable_name: megatools

      # Pipe-separated ('|') additional CLI arguments passed to megatools.
      # Default: ''
      extra_megadl_arguments: ''

    locations:
      # Provider-specific archive download folder override.
      # Default: '' (uses general locations.archive_dl_folder)
      archive_dl_folder: ''

  # Nyaa ('nyaa')
  nyaa:
    locations:
      # Provider-specific torrent download folder override.
      # Default: '' (uses general locations.torrent_dl_folder)
      torrent_dl_folder: ''

  # Nexus ('nexus')
  nexus:
    locations:
      # Provider-specific archive download folder override.
      # Default: '' (uses general locations.archive_dl_folder)
      archive_dl_folder: ''

  # Generic Provider ('generic')
  generic:
    locations:
      # Provider-specific archive download folder override.
      # Default: ''
      archive_dl_folder: ''

      # Provider-specific torrent download folder override.
      # Default: ''
      torrent_dl_folder: ''

  # Irodori ('irodori')
  irodori:
    general:
      # Politeness wait timer (in seconds) between requests.
      wait_timer: 6
      # Outbound HTTP timeout (in seconds).
      timeout_timer: 25

  # J18 ('j18')
  j18:
    general:
      wait_timer: 6
      timeout_timer: 25

  # 2D Market ('twodmarket')
  twodmarket:
    general:
      wait_timer: 6
      timeout_timer: 25

  # Wani Magazine ('wanimagazine')
  wanimagazine:
    general:
      wait_timer: 6
      timeout_timer: 25
"""


def save_default_yaml_file(path: str = "default.yaml") -> None:
    """Write the documented default configuration content to disk."""
    content = generate_default_yaml_content()
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    logger.info(f"Updated default configuration file at {path}")
