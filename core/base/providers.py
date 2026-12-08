from dataclasses import dataclass
import importlib
import importlib.util
import inspect
import logging
from collections.abc import Callable
from operator import itemgetter
from types import ModuleType
import typing
from typing import Any, Literal

from core.base.types import ProviderSettings
from core.base.setup_utilities import GeneralUtils

if typing.TYPE_CHECKING:
    from viewer import models
    from core.base import setup
    from core.base.matchers import Matcher
    from core.base.parsers import BaseParser
    from core.downloaders.handlers import BaseDownloader

    type AcceptableModules = type[BaseParser] | type[Matcher] | type[BaseDownloader]
else:
    type AcceptableModules = typing.Any

logger = logging.getLogger(__name__)

type StandardDownloaderKind = Literal["info", "fake"]


def make_standard_downloader(provider_slug: str, kind: StandardDownloaderKind) -> type["BaseDownloader"]:
    """Create a standard provider-bound InfoDownloader or FakeDownloader subclass."""
    from core.downloaders.handlers import BaseFakeDownloader, BaseInfoDownloader

    if kind == "info":
        base: type[BaseDownloader] = BaseInfoDownloader
        cls_name = "InfoDownloader"
    elif kind == "fake":
        base = BaseFakeDownloader
        cls_name = "FakeDownloader"
    else:
        raise ValueError(f"Unknown standard downloader kind: {kind!r}")

    return typing.cast(
        type["BaseDownloader"],
        type(
            cls_name,
            (base,),
            {
                "provider": provider_slug,
                "__module__": f"core.providers.{provider_slug}",
            },
        ),
    )


@dataclass(frozen=True)
class ProviderSpec:
    """Explicit descriptor exported as ``PROVIDER`` by each provider package.

    Replaces implicit reflection across magic submodule names while preserving full
    interoperability with ``ProviderContext``, ``Settings``, and the ``viewer.Provider`` table.
    """

    slug: str
    name: str = ""
    home_page: str = ""
    description: str = ""
    information: str = ""
    parsers: tuple[type["BaseParser"], ...] = ()
    matchers: tuple[type["Matcher"], ...] = ()
    downloaders: tuple[type["BaseDownloader"], ...] = ()
    standard_downloaders: tuple[StandardDownloaderKind, ...] = ()
    settings_class: type[ProviderSettings] | None = None
    settings_parser: Callable[["setup.Settings", dict[str, Any]], ProviderSettings] | None = None
    resolve_url: Callable[["models.Gallery"], str] | None = None
    resolve_thumbnail_url: Callable[["models.Gallery"], str] | None = None
    wanted_generator: Callable[..., Any] | None = None
    wanted_params: tuple[Any, ...] = ()
    constants: ModuleType | None = None
    # Capability flags (replace hardcoded provider slug checks in core/viewer).
    reliable_filesize: bool = True

    @property
    def display_name(self) -> str:
        return self.name or self.slug


def _get_provider_submodule_api(module_name: str, submodule_name: str) -> list[AcceptableModules]:
    sub_module = "{}.{}".format(module_name, submodule_name)
    try:
        importlib.import_module(module_name, package="__path__")
    except ImportError:
        return []
    if importlib.util.find_spec(sub_module):
        site = importlib.import_module(sub_module, package=module_name)
        if hasattr(site, "API"):
            return list(getattr(site, "API"))

    return []


def _get_provider_submodule_method(module_name: str, submodule_name: str, method_name: str) -> Callable | None:
    sub_module = "{}.{}".format(module_name, submodule_name)
    try:
        importlib.import_module(module_name, package="__path__")
    except ImportError:
        return None
    if importlib.util.find_spec(sub_module):
        site = importlib.import_module(sub_module, package=module_name)
        if hasattr(site, method_name):
            obj = getattr(site, method_name)
            if inspect.isfunction(obj):
                return obj
    return None


def _get_provider_submodule(module_name: str, submodule_name: str) -> ModuleType | None:
    sub_module = "{}.{}".format(module_name, submodule_name)
    try:
        importlib.import_module(module_name, package="__path__")
    except ImportError:
        return None
    if importlib.util.find_spec(sub_module):
        site = importlib.import_module(sub_module, package=module_name)
        return site
    return None


# We should only create one ProviderContext over the program lifetime,
# to avoid having to search the file system every time it's created.
# This is why this should be outside Settings
class ProviderContext:
    def __init__(self) -> None:
        self.specs: dict[str, ProviderSpec] = {}
        self.parsers: list[type["BaseParser"]] = []
        self.matchers: list[type["Matcher"]] = []
        self.downloaders: list[type["BaseDownloader"]] = []
        self.resolvers: list[tuple[str, Callable[["models.Gallery"], str]]] = []
        self._resolvers_by_provider: dict[str, Callable[["models.Gallery"], str]] = {}
        # Optional resolve_thumbnail_url of each provider: the URL to fetch a gallery's stored thumbnail_url from,
        # for providers that store a URL independent of a configurable server address.
        self.thumbnail_resolvers: dict[str, Callable[["models.Gallery"], str]] = {}
        self.settings_parsers: list[tuple[str, Callable[..., ProviderSettings]]] = []
        self._settings_parsers_by_provider: dict[str, Callable[..., ProviderSettings]] = {}
        self.wanted_generators: list[tuple[str, Callable[..., Any]]] = []
        self._wanted_generators_by_provider: dict[str, Callable[..., Any]] = {}
        # Query parameters of each provider's auto wanted sources (WANTED_PARAMS).
        self.wanted_params: dict[str, list[Any]] = {}
        self.constants: list[tuple[str, ModuleType]] = []
        self.names: list[str] = []

    def register_providers(self, module_name_list: list[str]) -> None:
        for module_name in module_name_list:
            self.register_provider(module_name)

    def register_spec(self, spec: ProviderSpec) -> None:
        from core.base.matchers import Matcher
        from core.base.parsers import BaseParser
        from core.downloaders.handlers import BaseDownloader

        provider_name = spec.slug
        self.specs[provider_name] = spec
        if provider_name not in self.names:
            self.names.append(provider_name)

        for parser_cls in spec.parsers:
            if parser_cls not in self.parsers and issubclass(parser_cls, BaseParser):
                self.register_parser(parser_cls)

        for matcher_cls in spec.matchers:
            if matcher_cls not in self.matchers and issubclass(matcher_cls, Matcher):
                self.register_matcher(matcher_cls)

        downloader_classes: list[type[BaseDownloader]] = list(spec.downloaders)
        existing_types = {(d.provider, d.type) for d in downloader_classes}
        for kind in spec.standard_downloaders:
            if (provider_name, kind) not in existing_types:
                downloader_classes.append(make_standard_downloader(provider_name, kind))
                existing_types.add((provider_name, kind))

        existing_registered_dls = {(d.provider, d.type) for d in self.downloaders}
        for downloader_cls in downloader_classes:
            if (
                downloader_cls not in self.downloaders
                and (downloader_cls.provider, downloader_cls.type) not in existing_registered_dls
                and issubclass(downloader_cls, BaseDownloader)
            ):
                self.register_downloader(downloader_cls)
                existing_registered_dls.add((downloader_cls.provider, downloader_cls.type))

        if spec.resolve_url and provider_name not in self._resolvers_by_provider:
            self.register_resolver(provider_name, spec.resolve_url)

        if spec.resolve_thumbnail_url:
            self.thumbnail_resolvers[provider_name] = spec.resolve_thumbnail_url

        settings_parser = spec.settings_parser or spec.settings_class
        if settings_parser and provider_name not in self._settings_parsers_by_provider:
            self.register_settings_parser(provider_name, settings_parser)

        if spec.wanted_generator and provider_name not in self._wanted_generators_by_provider:
            self.register_wanted_generator(provider_name, spec.wanted_generator)
            self.wanted_params[provider_name] = list(spec.wanted_params)

        if spec.constants and (provider_name, spec.constants) not in self.constants:
            self.register_constants(provider_name, spec.constants)

    def register_provider(self, module_name: str) -> None:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            logger.warning("Could not import provider module: %s", module_name)
            return

        spec = getattr(module, "PROVIDER", None)
        if spec is None:
            factory = getattr(module, "get_provider", None)
            if callable(factory):
                spec = factory()
        if isinstance(spec, ProviderSpec):
            self.register_spec(spec)
            return

        # Legacy convention-based fallback for providers that do not export PROVIDER.
        from core.base.matchers import Matcher
        from core.base.parsers import BaseParser
        from core.downloaders.handlers import BaseDownloader

        provider_name = module_name.split(".")[-1]
        if provider_name not in self.names:
            self.names.append(provider_name)

        parsers: list[type[BaseParser]] = []
        for member in _get_provider_submodule_api(module_name, "parsers"):
            if member not in self.parsers and issubclass(member, BaseParser):
                self.register_parser(member)
                parsers.append(member)

        matchers: list[type[Matcher]] = []
        for member in _get_provider_submodule_api(module_name, "matchers"):
            if member not in self.matchers and issubclass(member, Matcher):
                self.register_matcher(member)
                matchers.append(member)

        downloaders: list[type[BaseDownloader]] = []
        for member in _get_provider_submodule_api(module_name, "downloaders"):
            if member not in self.downloaders and issubclass(member, BaseDownloader):
                self.register_downloader(member)
                downloaders.append(member)

        resolver = _get_provider_submodule_method(module_name, "utilities", "resolve_url")
        if resolver and provider_name not in self._resolvers_by_provider:
            self.register_resolver(provider_name, resolver)

        thumbnail_resolver = _get_provider_submodule_method(module_name, "utilities", "resolve_thumbnail_url")
        if thumbnail_resolver:
            self.thumbnail_resolvers[provider_name] = thumbnail_resolver

        settings_parser = _get_provider_submodule_method(module_name, "settings", "parse_config")
        if settings_parser and provider_name not in self._settings_parsers_by_provider:
            self.register_settings_parser(provider_name, settings_parser)

        wanted_generator = _get_provider_submodule_method(module_name, "wanted", "wanted_generator")
        wanted_params: list[Any] = []
        if wanted_generator and provider_name not in self._wanted_generators_by_provider:
            self.register_wanted_generator(provider_name, wanted_generator)
            wanted_module = _get_provider_submodule(module_name, "wanted")
            wanted_params = list(getattr(wanted_module, "WANTED_PARAMS", []) or [])
            self.wanted_params[provider_name] = wanted_params

        constants_module = _get_provider_submodule(module_name, "constants")
        if constants_module and (provider_name, constants_module) not in self.constants:
            self.register_constants(provider_name, constants_module)

        self.specs[provider_name] = ProviderSpec(
            slug=provider_name,
            name=getattr(constants_module, "friendly_name", "") if constants_module else "",
            home_page=getattr(constants_module, "home_page", "") if constants_module else "",
            description=getattr(constants_module, "description", "") if constants_module else "",
            information=getattr(constants_module, "information", "") if constants_module else "",
            parsers=tuple(parsers),
            matchers=tuple(matchers),
            downloaders=tuple(downloaders),
            settings_parser=settings_parser,
            resolve_url=resolver,
            resolve_thumbnail_url=thumbnail_resolver,
            wanted_generator=wanted_generator,
            wanted_params=tuple(wanted_params),
            constants=constants_module,
        )

    def get_spec(self, slug: str) -> ProviderSpec | None:
        return self.specs.get(slug)

    def get_specs(self) -> list[ProviderSpec]:
        return list(self.specs.values())

    def unreliable_filesize_providers(self) -> list[str]:
        return [spec.slug for spec in self.specs.values() if not spec.reliable_filesize]

    def register_parser(self, obj: type["BaseParser"]) -> None:
        if inspect.isclass(obj):
            if obj.name and not obj.ignore:
                self.parsers.append(obj)

    def register_matcher(self, obj: type["Matcher"]) -> None:
        if inspect.isclass(obj):
            if obj.provider and obj.name:
                self.matchers.append(obj)

    def register_downloader(self, obj: type["BaseDownloader"]) -> None:
        if inspect.isclass(obj):
            if obj.provider and obj.type:
                self.downloaders.append(obj)

    def register_resolver(self, provider_name: str, obj: Callable[["models.Gallery"], str]) -> None:
        self.resolvers.append((provider_name, obj))
        self._resolvers_by_provider[provider_name] = obj

    def register_settings_parser(self, provider_name: str, obj: Callable[..., ProviderSettings]) -> None:
        self.settings_parsers.append((provider_name, obj))
        self._settings_parsers_by_provider[provider_name] = obj

    def register_wanted_generator(self, provider_name: str, obj: Callable[..., Any]) -> None:
        self.wanted_generators.append((provider_name, obj))
        self._wanted_generators_by_provider[provider_name] = obj

    def register_constants(self, provider_name: str, obj: ModuleType) -> None:
        self.constants.append((provider_name, obj))

    def _ordered_parser_classes(self, parser_classes: list[type["BaseParser"]]) -> list[type["BaseParser"]]:
        ordered: list[type["BaseParser"]] = []
        for parser in parser_classes:
            if getattr(parser, "name") == "generic":
                ordered.append(parser)
            else:
                ordered.insert(0, parser)
        return ordered

    def _filter_parser_classes(
        self, filter_name: str | None = None, filter_names: list[str] | None = None
    ) -> list[type["BaseParser"]]:
        if filter_name:
            exact = [p for p in self.parsers if getattr(p, "name") == filter_name]
            matched = exact if exact else [p for p in self.parsers if filter_name in getattr(p, "name")]
            return self._ordered_parser_classes(matched)
        if filter_names:
            matched = []
            for current_filter_name in filter_names:
                exact = [p for p in self.parsers if getattr(p, "name") == current_filter_name]
                candidates = exact if exact else [p for p in self.parsers if current_filter_name in getattr(p, "name")]
                for candidate in candidates:
                    if candidate not in matched:
                        matched.append(candidate)
            return self._ordered_parser_classes(matched)
        return self._ordered_parser_classes(self.parsers)

    def get_parsers(
        self, settings: "setup.Settings", filter_name: str | None = None, filter_names: list[str] | None = None
    ) -> list["BaseParser"]:
        return [parser(settings) for parser in self._filter_parser_classes(filter_name, filter_names)]

    def get_parsers_classes(self, filter_name: str | None = None) -> list[type["BaseParser"]]:
        return self._filter_parser_classes(filter_name=filter_name)

    def match_gallery_url(self, url: str, settings: "setup.Settings | None" = None) -> list[tuple[str, str]]:
        """Statelessly match ``url`` against registered parsers, returning ``(gid, provider)`` pairs.

        Avoids instantiating ``BaseParser`` and its ``BaseDownloader`` instances on hot web/API paths.
        """
        if not url:
            return []
        matches: list[tuple[str, str]] = []
        for parser_cls in self.get_parsers_classes():
            if not parser_cls.id_from_url_implemented():
                continue
            if not parser_cls.accepts_url(url, settings):
                continue
            gid = parser_cls.id_from_url(url)
            if gid:
                matches.append((gid, parser_cls.name))
        return matches

    def match_first_gallery_url(self, url: str, settings: "setup.Settings | None" = None) -> tuple[str, str] | None:
        """Return the first ``(gid, provider)`` pair matching ``url``, or ``None``."""
        if not url:
            return None
        for parser_cls in self.get_parsers_classes():
            if not parser_cls.id_from_url_implemented():
                continue
            if not parser_cls.accepts_url(url, settings):
                continue
            gid = parser_cls.id_from_url(url)
            if gid:
                return gid, parser_cls.name
        return None

    def get_downloaders(
        self,
        settings: "setup.Settings",
        general_utils: GeneralUtils,
        filter_provider: str | None = None,
        filter_type: str | None = None,
        force: bool = False,
        priorities: dict[str, int] | None = None,
    ) -> list[tuple["BaseDownloader", int]]:

        # Use provided priorities, or fall back to the ones in settings.
        priorities_to_use = dict(priorities if priorities is not None else settings.downloaders)

        # Resolve any active custom downloaders
        if hasattr(settings, "custom_downloaders") and settings.custom_downloaders:
            for custom_name, targets in settings.custom_downloaders.items():
                if priorities_to_use.get(custom_name, -1) > 0:
                    for target_name, rel_priority in targets.items():
                        if priorities_to_use.get(target_name, -1) <= 0:
                            priorities_to_use[target_name] = rel_priority

        result_downloaders = []
        for downloader_class in self.downloaders:
            # --- 1. Filter Logic ---
            # If a filter is set, the downloader must match it.
            # If a filter is not set, it's considered a pass.
            passes_provider_filter = (not filter_provider) or (filter_provider in downloader_class.valid_providers())
            passes_type_filter = (not filter_type) or (filter_type == downloader_class.type)

            if not (passes_provider_filter and passes_type_filter):
                continue  # Skip this downloader if it fails any filter

            # --- 2. Priority and Instantiation Logic ---
            # Determine the priority for the downloader that passed the filters.
            priority = None
            if force:
                priority = 1  # Forced downloaders get a priority of 1
            else:
                handler_name = str(downloader_class)
                # Use .get() for safe dictionary access to avoid KeyErrors
                p = priorities_to_use.get(handler_name)
                if p is not None and p >= 0:
                    priority = p

            # If a valid priority was determined, instantiate and add to the list.
            if priority is not None:
                instance = downloader_class(settings, general_utils)
                result_downloaders.append((instance, priority))

        # --- 3. Final Sort ---
        # Sort the collected downloaders by their priority.
        return sorted(result_downloaders, key=itemgetter(1))

    def get_downloaders_name_priority(
        self,
        settings: "setup.Settings",
        filter_provider: str | None = None,
        filter_type: str | None = None,
    ) -> list[tuple[str, int]]:
        downloaders = list()
        for downloader_class in self.downloaders:
            handler_name = str(downloader_class)
            passes_provider_filter = (not filter_provider) or (filter_provider in downloader_class.valid_providers())
            passes_type_filter = (not filter_type) or (filter_type == downloader_class.type)

            if not (passes_provider_filter and passes_type_filter):
                continue  # Skip this downloader if it fails any filter

            if handler_name in settings.downloaders:
                downloaders.append((handler_name, settings.downloaders[handler_name]))
            else:
                downloaders.append((handler_name, -1))

        if hasattr(settings, "custom_downloaders") and settings.custom_downloaders:
            for custom_name in settings.custom_downloaders.keys():
                custom_provider = settings.get_custom_downloader_provider(custom_name)
                passes_provider_filter = (not filter_provider) or (filter_provider == custom_provider)
                passes_type_filter = not filter_type

                if not (passes_provider_filter and passes_type_filter):
                    continue

                if custom_name in settings.downloaders:
                    downloaders.append((custom_name, settings.downloaders[custom_name]))
                else:
                    downloaders.append((custom_name, -1))

        return sorted(downloaders, key=itemgetter(1), reverse=True)

    def get_matchers(
        self, settings: "setup.Settings", filter_name: str | None = None, force: bool = False, matcher_type: str = ""
    ) -> list[tuple["Matcher", int]]:
        matchers_list = list()
        if matcher_type:
            packages_filtered = [x for x in self.matchers if x.type == matcher_type]
        else:
            packages_filtered = self.matchers
        for matcher in packages_filtered:
            matcher_name = str(matcher)
            if filter_name:
                if filter_name in matcher_name:
                    if force:
                        matcher_instance = matcher(settings)
                        matchers_list.append((matcher_instance, 1))
                    else:
                        if matcher_name in settings.matchers and settings.matchers[matcher_name] >= 0:
                            matcher_instance = matcher(settings)
                            matchers_list.append((matcher_instance, settings.matchers[matcher_name]))
            else:
                if force:
                    matcher_instance = matcher(settings)
                    matchers_list.append((matcher_instance, 1))
                else:
                    if matcher_name in settings.matchers and settings.matchers[matcher_name] >= 0:
                        matcher_instance = matcher(settings)
                        matchers_list.append((matcher_instance, settings.matchers[matcher_name]))

        return sorted(matchers_list, key=itemgetter(1))

    def get_matchers_name_priority(
        self, settings: "setup.Settings", filter_name: str | None = None, matcher_type: str = ""
    ) -> list[tuple[str, int]]:
        matchers_list = list()
        if matcher_type:
            packages_filtered = [x for x in self.matchers if x.type == matcher_type]
        else:
            packages_filtered = self.matchers
        for matcher in packages_filtered:
            matcher_name = str(matcher)
            if filter_name:
                if filter_name in matcher_name:
                    if matcher_name in settings.matchers:
                        matchers_list.append((matcher_name, settings.matchers[matcher_name]))
                    else:
                        matchers_list.append((matcher_name, -1))
            else:
                if matcher_name in settings.matchers:
                    matchers_list.append((matcher_name, settings.matchers[matcher_name]))
                else:
                    matchers_list.append((matcher_name, -1))

        return sorted(matchers_list, key=itemgetter(1), reverse=True)

    def resolve_all_urls(self, gallery: "models.Gallery") -> str:
        methods = self.get_resolve_methods(gallery.provider)
        for method in methods:
            return method(gallery)
        return "Can't reconstruct URL"

    def resolve_thumbnail_url(self, gallery: "models.Gallery") -> str:
        """The URL to fetch the gallery's thumbnail from: its thumbnail_url, resolved by its provider if needed."""
        thumbnail_url = gallery.thumbnail_url or ""
        resolver = self.thumbnail_resolvers.get(gallery.provider or "")
        if resolver is None or not thumbnail_url:
            return thumbnail_url
        return resolver(gallery) or thumbnail_url

    def get_resolve_methods(self, filter_name: str | None = None) -> list[Callable]:
        if filter_name:
            exact = self._resolvers_by_provider.get(filter_name)
            return [exact] if exact is not None else []
        return [method for _, method in self.resolvers]

    def get_wanted_generators(self, filter_name: str | None = None) -> list[Callable]:
        if filter_name:
            exact = self._wanted_generators_by_provider.get(filter_name)
            return [exact] if exact is not None else []
        return [method for _, method in self.wanted_generators]

    def get_wanted_generator(self, provider_name: str) -> Callable | None:
        """The wanted generator of a provider (exact name), if it has one."""
        return self._wanted_generators_by_provider.get(provider_name)

    def get_wanted_params(self, provider_name: str) -> list[Any]:
        """The query parameters (WantedParam) of a provider's auto wanted sources."""
        return self.wanted_params.get(provider_name, [])

    def wanted_provider_names(self) -> list[str]:
        """The providers with a wanted generator, in registration order."""
        return list(dict.fromkeys(name for name, _ in self.wanted_generators))

    def get_constants(self, filter_name: str | None = None) -> list[ModuleType]:
        constants_list = list()
        for module_tuple in self.constants:
            module_name = module_tuple[0]
            if filter_name:
                if module_name == filter_name:
                    constants_list.append(module_tuple[1])
            else:
                constants_list.append(module_tuple[1])

        return constants_list
