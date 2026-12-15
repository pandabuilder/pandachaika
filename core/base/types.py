import importlib
import logging
import statistics
from dataclasses import dataclass, field
from datetime import datetime
import typing
from typing import Any, ClassVar, Generic, TypeVar, overload

from core.base.config_models import BaseProviderConfig, parse_ssl_verify

if typing.TYPE_CHECKING:
    from core.base.setup import Settings

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


# gid and provider are mandatory, since they are a unique constraint on the database.
class GalleryData:
    _subclasses: ClassVar[dict[str, type["GalleryData"]]] = {}

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        GalleryData._subclasses[f"{cls.__module__}.{cls.__qualname__}"] = cls

    def __init__(
        self,
        gid: str,
        provider: str,
        token: str | None = None,
        link: str | None = None,
        tags: list[str] | None = None,
        title: str | None = None,
        title_jpn: str | None = None,
        comment: str | None = None,
        gallery_container_gid: str | None = None,
        gallery_contains_gids: list[str] | None = None,
        magazine_gid: str | None = None,
        magazine_chapters_gids: list[str] | None = None,
        category: str | None = None,
        posted: datetime | None = None,
        filesize: int | None = None,
        filecount: int | None = None,
        expunged: int | None = None,
        rating: float | str | None = None,
        fjord: bool | None = None,
        hidden: bool | None = None,
        disowned: bool | None = None,
        uploader: str | None = None,
        thumbnail_url: str | None = None,
        dl_type: str | None = None,
        public: bool | None = None,
        content: str | None = None,
        archiver_key: str | None = None,
        root: str | None = None,
        filename: str | None = None,
        queries: int | None = None,
        thumbnail: str | None = None,
        status: int | None = None,
        origin: int | None = None,
        first_gallery_gid: str | None = None,
        parent_gallery_gid: str | None = None,
        extra_provider_data: list[tuple[str, str, Any]] | None = None,
        provider_metadata: str | None = None,
        reason: str | None = None,
        **kwargs: Any,
    ) -> None:
        self.gid = gid
        self.token = token
        self.link = link
        if tags:
            self.tags = tags
        else:
            self.tags = []
        self.gallery_container_gid = gallery_container_gid
        self.gallery_contains_gids = gallery_contains_gids
        self.magazine_gid = magazine_gid
        self.magazine_chapters_gids = magazine_chapters_gids
        self.first_gallery_gid = first_gallery_gid
        self.parent_gallery_gid = parent_gallery_gid
        self.provider = provider
        self.title = title
        self.title_jpn = title_jpn
        self.comment = comment
        self.category = category
        self.posted = posted
        self.filesize = int(filesize) if filesize is not None else None
        self.filecount = int(filecount) if filecount is not None else None
        self.uploader = uploader
        self.thumbnail = thumbnail
        self.thumbnail_url = thumbnail_url
        self.dl_type = dl_type
        self.expunged = expunged
        self.disowned = disowned
        if rating in (None, ""):
            self.rating: float | None = None
        else:
            try:
                self.rating = float(rating)
            except (TypeError, ValueError):
                self.rating = None
        self.fjord = fjord
        self.hidden = hidden
        self.public = public
        self.status = status
        self.origin = origin
        self.reason = reason
        self.content = content
        self.archiver_key = archiver_key
        self.root = root
        self.filename = filename
        self.queries = queries
        self.extra_data: dict = {}
        self.extra_provider_data = extra_provider_data
        self.provider_metadata = provider_metadata

    def __str__(self) -> str:
        return str(self.__dict__)

    def __repr__(self) -> str:
        return str(self.__dict__)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, GalleryData):
            return False
        return self.__dict__ == other.__dict__

    def to_dict(self) -> dict[str, Any]:
        data = dict(self.__dict__)
        if isinstance(data.get("posted"), datetime):
            data["posted"] = data["posted"].isoformat()
        if type(self) is not GalleryData:
            data["_gallery_data_class"] = f"{type(self).__module__}.{type(self).__qualname__}"
        return data

    @classmethod
    def _resolve_subclass(cls, class_path: str) -> type["GalleryData"] | None:
        if class_path in cls._subclasses:
            return cls._subclasses[class_path]
        if class_path.startswith("core.") and "." in class_path:
            module_name, _, attr_name = class_path.rpartition(".")
            try:
                module = importlib.import_module(module_name)
                candidate = getattr(module, attr_name, None)
                if isinstance(candidate, type) and issubclass(candidate, cls):
                    cls._subclasses[class_path] = candidate
                    return candidate
            except Exception:
                return None
        return None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GalleryData":
        data_copy = dict(data)
        class_path = data_copy.pop("_gallery_data_class", None)
        target_cls: type[GalleryData] = cls
        if cls is GalleryData:
            if isinstance(class_path, str):
                target_cls = cls._resolve_subclass(class_path) or cls
            elif "temp_archive" in data_copy or "archives" in data_copy:
                target_cls = cls._resolve_subclass("core.providers.chaika.utilities.ChaikaGalleryData") or cls
        posted_val = data_copy.get("posted")
        if isinstance(posted_val, str):
            try:
                data_copy["posted"] = datetime.fromisoformat(posted_val)
            except ValueError:
                pass
        extra_data = data_copy.pop("extra_data", {})
        instance = target_cls(**data_copy)
        if isinstance(extra_data, dict):
            instance.extra_data.update(extra_data)
        return instance


type DataDict = dict[str, Any]

type MatchesValues = tuple[str, GalleryData, float]


# Re-exported from core.base.config_models for backwards compatibility.
__all_ssl_verify = parse_ssl_verify

_PROVIDER_INTERNAL_ATTRS = frozenset({"config_model", "_prev_values"})


class _ProviderField(Generic[_T]):
    """A ``ProviderSettings`` attribute stored on its Pydantic ``config_model``.

    Reads and writes go directly through the underlying Pydantic model (with assignment
    validation), and ``__delete__`` restores the prior value so ``unittest.mock.patch.object``
    (both with and without ``create=True``) cleans up cleanly.
    """

    def __init__(self, section: str | None = None, field: str | None = None) -> None:
        self.section = section
        self.field = field or ""
        self.name = ""

    def __set_name__(self, owner: type, name: str) -> None:
        self.name = name
        if not self.field:
            self.field = name

    @overload
    def __get__(self, obj: None, objtype: type | None = None) -> "_ProviderField[_T]": ...
    @overload
    def __get__(self, obj: object, objtype: type | None = None) -> _T: ...
    def __get__(self, obj: object | None, objtype: type | None = None) -> "_T | _ProviderField[_T]":
        if obj is None:
            return self
        target = getattr(obj, "config_model")
        if self.section:
            target = getattr(target, self.section)
        return getattr(target, self.field)

    def __set__(self, obj: object, value: _T) -> None:
        target = getattr(obj, "config_model")
        if self.section:
            target = getattr(target, self.section)
        prev_map: dict[str, list[Any]] | None = getattr(obj, "_prev_values", None)
        if prev_map is not None:
            stack = prev_map.setdefault(self.name, [])
            stack.append(getattr(target, self.field))
            if len(stack) > 16:
                del stack[:-16]
        setattr(target, self.field, value)

    def __delete__(self, obj: object) -> None:
        prev_map: dict[str, list[Any]] | None = getattr(obj, "_prev_values", None)
        if prev_map and prev_map.get(self.name):
            prev_val = prev_map[self.name].pop()
            target = getattr(obj, "config_model")
            if self.section:
                target = getattr(target, self.section)
            setattr(target, self.field, prev_val)


class ProviderSettings:
    """Runtime settings wrapper backed directly by a Pydantic ``BaseProviderConfig`` model."""

    config_model_class: ClassVar[type[BaseProviderConfig]] = BaseProviderConfig
    use_model_default_wait_timer: ClassVar[bool] = False

    cookies = _ProviderField[DataDict](field="cookies")
    headers = _ProviderField[DataDict](field="headers")
    proxies = _ProviderField[DataDict](field="proxies")

    timeout_timer = _ProviderField[int]("general")
    ssl_verify = _ProviderField[bool | str]("general")
    wait_timer = _ProviderField[float]("general")
    stop_page_number = _ProviderField[int | None]("general")
    stop_on_seen_links = _ProviderField[bool]("general")
    autoupdater_enable = _ProviderField[bool]("general")
    autoupdater_timer = _ProviderField[float]("general")
    autoupdater_buffer_back = _ProviderField[int]("general")
    autoupdater_buffer_after = _ProviderField[int]("general")
    queue_archive_downloads = _ProviderField[bool | None]("general")
    max_parallel_archive_downloads = _ProviderField[int]("general")

    def __init__(self, global_settings: "Settings", config: dict[str, Any]) -> None:
        self._prev_values: dict[str, list[Any]] = {}
        self.config_model: BaseProviderConfig = self.config_model_class()
        self._apply_global_defaults(global_settings)

        if isinstance(config, dict) and config:
            # Top-level queue overrides (general section wins if both are set).
            if config.get("queue_archive_downloads") is not None:
                self.config_model.general.queue_archive_downloads = bool(config["queue_archive_downloads"])
            if config.get("max_parallel_archive_downloads") is not None:
                self.config_model.general.max_parallel_archive_downloads = int(config["max_parallel_archive_downloads"])

            # Apply sections through the Pydantic model.
            section_payload = {
                k: v for k, v in config.items() if k not in ("queue_archive_downloads", "max_parallel_archive_downloads")
            }
            self.config_model.update_from_dict(section_payload)

            # Copy dict sections so mutations never alias caller config dicts.
            self.config_model.cookies = dict(self.config_model.cookies)
            self.config_model.headers = dict(self.config_model.headers)
            explicit_proxies = dict(config.get("proxies") or {})
            if self.config_model.general.proxy:
                self.config_model.proxies = {
                    "http": self.config_model.general.proxy,
                    "https": self.config_model.general.proxy,
                    **explicit_proxies,
                }
            else:
                self.config_model.proxies = explicit_proxies

        # Runtime-only fields (not part of YAML config schema).
        self.monitored_link: Any | None = None
        self.already_seen_links_mode: str = getattr(global_settings, "already_seen_links_mode", "dont_use")
        self.how_long_after_already_seen: Any | None = getattr(global_settings, "how_long_after_already_seen", None)

    def _apply_global_defaults(self, global_settings: "Settings") -> None:
        general = self.config_model.general
        general.timeout_timer = global_settings.timeout_timer
        if not self.use_model_default_wait_timer:
            general.wait_timer = float(global_settings.wait_timer)
        general.stop_on_seen_links = bool(getattr(global_settings, "stop_on_seen_links", False))
        general.autoupdater_enable = global_settings.autoupdater.enable
        general.autoupdater_timer = global_settings.autoupdater.cycle_timer
        general.autoupdater_buffer_back = global_settings.autoupdater.buffer_back
        general.autoupdater_buffer_after = global_settings.autoupdater.buffer_after

    @classmethod
    def model_field_names(cls) -> list[str]:
        """Names of all attributes delegated to ``config_model`` across the class hierarchy."""
        seen: set[str] = set()
        names: list[str] = []
        for klass in reversed(cls.__mro__):
            for name, value in vars(klass).items():
                if isinstance(value, _ProviderField) and name not in seen:
                    seen.add(name)
                    names.append(name)
        return names

    def attribute_items(self) -> list[tuple[str, Any]]:
        """Runtime attributes plus model-backed attributes, excluding internal storage."""
        items: list[tuple[str, Any]] = [
            (k, v) for k, v in vars(self).items() if k not in _PROVIDER_INTERNAL_ATTRS
        ]
        items.extend((name, getattr(self, name)) for name in self.model_field_names())
        items.append(("proxy", self.proxy))
        return items

    def to_pydantic(self) -> BaseProviderConfig:
        """Return the backing Pydantic provider config model."""
        return self.config_model

    @property
    def proxy(self) -> str:
        return self.config_model.general.proxy

    @proxy.setter
    def proxy(self, value: str | None) -> None:
        stack = self._prev_values.setdefault("proxy", [])
        stack.append((self.config_model.general.proxy, dict(self.config_model.proxies)))
        if len(stack) > 16:
            del stack[:-16]
        proxy_str = str(value) if value else ""
        self.config_model.general.proxy = proxy_str
        if proxy_str:
            self.config_model.proxies = {"http": proxy_str, "https": proxy_str}
        else:
            self.config_model.proxies = {}

    @proxy.deleter
    def proxy(self) -> None:
        if self._prev_values.get("proxy"):
            prev_proxy, prev_proxies = self._prev_values["proxy"].pop()
            self.config_model.general.proxy = prev_proxy
            self.config_model.proxies = prev_proxies

    @property
    def stop_on_seen_link(self) -> bool:
        return self.stop_on_seen_links

    @stop_on_seen_link.setter
    def stop_on_seen_link(self, value: bool) -> None:
        self.stop_on_seen_links = value


class ArchiveProviderSettings(ProviderSettings):
    """Provider settings with an overridable ``locations.archive_dl_folder``."""

    archive_dl_folder = _ProviderField[str]("locations")

    def _apply_global_defaults(self, global_settings: "Settings") -> None:
        super()._apply_global_defaults(global_settings)
        self.config_model.locations.archive_dl_folder = global_settings.archive_dl_folder


class TorrentProviderSettings(ProviderSettings):
    """Provider settings with an overridable ``locations.torrent_dl_folder``."""

    torrent_dl_folder = _ProviderField[str]("locations")

    def _apply_global_defaults(self, global_settings: "Settings") -> None:
        super()._apply_global_defaults(global_settings)
        self.config_model.locations.torrent_dl_folder = global_settings.torrent_dl_folder


class DownloadProviderSettings(ArchiveProviderSettings):
    """Provider settings with overridable ``archive_dl_folder`` and ``torrent_dl_folder``."""

    torrent_dl_folder = _ProviderField[str]("locations")

    def _apply_global_defaults(self, global_settings: "Settings") -> None:
        super()._apply_global_defaults(global_settings)
        self.config_model.locations.torrent_dl_folder = global_settings.torrent_dl_folder


class TorrentClient:
    name = "torrent"
    convert_to_base64 = False
    send_url = False
    type = "torrent_handler"

    def __init__(
        self, address: str = "localhost", port: int = 9091, user: str = "", password: str = "", secure: bool = True
    ) -> None:
        self.address = address
        self.port = str(port)
        self.user = user
        self.password = password
        self.secure = secure
        self.total_size = 0
        self.expected_torrent_name = ""
        self.expected_torrent_extension = ""
        self.set_expected = True
        self.error = ""

    def add_torrent(
        self, torrent_data: str | bytes, download_dir: str | None = None
    ) -> tuple[bool, str | None]:
        return False, None

    def add_url(self, torrent_data: str, download_dir: str | None = None) -> tuple[bool, str | None]:
        return False, None

    def get_download_progress[TorrentKey](
        self, download_list: list[tuple[str, TorrentKey]]
    ) -> list[tuple[TorrentKey, float]] | None:
        """Progress (0-100) of the torrents the client knows about. Torrents missing from the client are
        left out of the result. Returns None when the client could not be queried."""
        return None

    def connect(self) -> bool:
        return False

    def get_file_paths(self, torrent_id: str) -> list[str] | None:
        """Paths of the torrent's files, relative to its save folder ("root folder/file" for multi-file torrents).
        Empty while the client has no metadata (magnet links). None when the client could not be queried."""
        return None

    def rename_path(self, torrent_id: str, path: str, new_name: str) -> bool:
        """Rename the last component of ``path`` (a file or a folder of the torrent) to ``new_name``, on disk too."""
        return False

    def clean_file_names(self, torrent_id: str) -> list[tuple[str, str]] | None:
        """Rename the torrent's files and folders whose names have control characters (an embedded newline breaks
        FTP transfers, see remove_control_characters). Returns the renames done as (old path, new name), or None
        when the client does not support it or could not be queried."""
        from core.base.utilities import plan_control_character_renames

        paths = self.get_file_paths(torrent_id)
        if paths is None:
            return None
        done: list[tuple[str, str]] = []
        for path, new_name in plan_control_character_renames(paths):
            if self.rename_path(torrent_id, path, new_name):
                done.append((path, new_name))
            else:
                logger.warning(
                    "Could not rename {!r} to {!r} in torrent {} ({}): {}".format(
                        path, new_name, torrent_id, self.name, self.error
                    )
                )
        return done


type QueueItem = dict[str, Any]


@dataclass
class ArchiveGenericFile:
    file_name: str
    file_size: float = 0
    position: int = 1


@dataclass
class ArchiveStatisticsCalculator:
    filesize: list[int] = field(default_factory=list)
    height: list[int] = field(default_factory=list)
    width: list[int] = field(default_factory=list)
    image_mode: list[str] = field(default_factory=list)
    is_horizontal: list[bool] = field(default_factory=list)
    file_type: list[str] = field(default_factory=list)

    def set_values(
        self,
        filesize: int | None,
        height: int | None,
        width: int | None,
        image_mode: str | None,
        is_horizontal: bool | None,
        file_type: str | None
    ) -> None:
        if filesize is not None:
            self.filesize.append(filesize)
        if height is not None:
            self.height.append(height)
        if width is not None:
            self.width.append(width)
        if image_mode is not None:
            self.image_mode.append(image_mode)
        if is_horizontal is not None:
            self.is_horizontal.append(is_horizontal)
        if file_type is not None:
            self.file_type.append(file_type)

    def mean(self, attr: str) -> float | None:
        if hasattr(self, attr):
            value = getattr(self, attr)
            if len(value) < 1:
                return None
            return statistics.mean(value)
        raise TypeError("Invalid attribute")

    def mode(self, attr: str) -> typing.Any:
        if hasattr(self, attr):
            value = getattr(self, attr)
            if len(value) < 1:
                return None
            return statistics.mode(value)
        raise TypeError("Invalid attribute")

    def stddev(self, attr: str) -> typing.Any:
        if hasattr(self, attr):
            value = getattr(self, attr)
            if len(value) < 1:
                return None
            return statistics.pstdev(value)
        raise TypeError("Invalid attribute")

    def eq_to_value(self, attr: str, compare: typing.Any) -> typing.Any:
        if hasattr(self, attr):
            value = getattr(self, attr)
            if len(value) < 1:
                return None
            return len([x for x in value if x == compare])/len(value)
        raise TypeError("Invalid attribute")