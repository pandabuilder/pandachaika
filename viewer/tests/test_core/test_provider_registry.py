import copy
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase, TestCase
from pydantic import ValidationError

from core.base.config_models import (
    ChaikaProviderConfig,
    DoujinshiMirrorProviderConfig,
    FakkuProviderConfig,
    MegaProviderConfig,
    PandaProviderConfig,
)
from core.base.parsers import BaseParser
from core.base.providers import ProviderContext, ProviderSpec, make_standard_downloader
from core.base.setup import Settings
from core.base.types import (
    ArchiveProviderSettings,
    DownloadProviderSettings,
    GalleryData,
    ProviderSettings,
    TorrentProviderSettings,
)
from core.downloaders.handlers import BaseDownloader
from core.providers.chaika.settings import OwnSettings as ChaikaSettings
from core.providers.doujinshi_mirror.settings import OwnSettings as DoujinshiMirrorSettings
from core.providers.fakku.settings import OwnSettings as FakkuSettings
from core.providers.mega.settings import OwnSettings as MegaSettings
from core.providers.panda.settings import OwnSettings as PandaSettings
from viewer.models import Gallery
from workers.serialization import deserialize_settings_options, serialize_settings_options


class _DummyParser(BaseParser):
    name = "dummy"
    accepted_urls = ["dummy.example/g/"]

    def __init__(self, settings_obj: Settings) -> None:
        super().__init__(settings_obj)
        self.dispatched: list[GalleryData] = []
        self.fetched_urls: list[str] = []

    @staticmethod
    def id_from_url(url: str) -> str | None:
        if "dummy.example/g/" in url:
            return url.rstrip("/").split("/")[-1]
        return None

    def fetch_gallery_data(self, url: str) -> GalleryData | None:
        self.fetched_urls.append(url)
        gid = self.id_from_url(url)
        if not gid:
            return None
        return GalleryData(gid=gid, provider=self.name, link=url, title=f"Dummy {gid}")

    def pass_gallery_data_to_downloaders(self, gallery_data_list, gallery_wanted_lists):
        self.dispatched.extend(gallery_data_list)


class ProviderContextIsolationAndSpecTests(SimpleTestCase):
    def test_builtin_providers_register_as_specs(self):
        ctx = settings.PROVIDER_CONTEXT
        expected_slugs = {
            "generic",
            "fakku",
            "mugimugi",
            "doujinshi_mirror",
            "nhentai",
            "panda",
            "chaika",
            "mega",
            "nexus",
            "twodmarket",
            "nyaa",
            "irodori",
            "wanimagazine",
            "j18",
        }
        self.assertTrue(expected_slugs.issubset(set(ctx.specs.keys())))
        self.assertEqual(len(ctx.get_specs()), len(ctx.specs))

        # Standard downloaders generated for metadata-only providers
        dl_names = {str(dl) for dl in ctx.downloaders}
        for expected in (
            "irodori_info",
            "irodori_fake",
            "fakku_info",
            "fakku_fake",
            "doujinshi_mirror_info",
            "doujinshi_mirror_fake",
            "j18_info",
            "twodmarket_info",
        ):
            self.assertIn(expected, dl_names)

        # Capability flag replaces hardcoded fakku check
        self.assertIn("fakku", ctx.unreliable_filesize_providers())
        self.assertNotIn("panda", ctx.unreliable_filesize_providers())

    def test_provider_context_instances_are_isolated(self):
        ctx_a = ProviderContext()
        ctx_b = ProviderContext()

        spec = ProviderSpec(
            slug="isolated_provider",
            name="Isolated",
            parsers=(_DummyParser,),
            standard_downloaders=("info", "fake"),
            settings_class=ProviderSettings,
            resolve_url=lambda g: f"https://isolated.example/{g.gid}",
        )
        ctx_a.register_spec(spec)

        self.assertIn("isolated_provider", ctx_a.specs)
        self.assertNotIn("isolated_provider", ctx_b.specs)
        self.assertNotIn("isolated_provider", settings.PROVIDER_CONTEXT.specs)
        self.assertEqual(len(ctx_a.downloaders), 2)
        self.assertEqual(ctx_b.downloaders, [])

    def test_exact_slug_lookup_prevents_substring_collisions(self):
        class AlphaParser(BaseParser):
            name = "alpha"
            accepted_urls = ["alpha.example/"]

        class AlphaMirrorParser(BaseParser):
            name = "alpha_mirror"
            accepted_urls = ["alpha-mirror.example/"]

        def alpha_resolver(g):
            return f"https://alpha.example/{g.gid}"

        def alpha_mirror_resolver(g):
            return f"https://alpha-mirror.example/{g.gid}"

        def alpha_wanted(*_args):
            return None

        def alpha_mirror_wanted(*_args):
            return None

        ctx = ProviderContext()
        ctx.register_spec(
            ProviderSpec(
                slug="alpha",
                parsers=(AlphaParser,),
                resolve_url=alpha_resolver,
                wanted_generator=alpha_wanted,
            )
        )
        ctx.register_spec(
            ProviderSpec(
                slug="alpha_mirror",
                parsers=(AlphaMirrorParser,),
                resolve_url=alpha_mirror_resolver,
                wanted_generator=alpha_mirror_wanted,
            )
        )

        self.assertEqual(ctx.get_parsers_classes("alpha"), [AlphaParser])
        self.assertEqual(ctx.get_resolve_methods("alpha"), [alpha_resolver])
        self.assertEqual(ctx.get_wanted_generators("alpha"), [alpha_wanted])
        self.assertEqual(ctx.get_wanted_generators("alpha_mirror"), [alpha_mirror_wanted])

    def test_make_standard_downloader(self):
        info_cls = make_standard_downloader("sample", "info")
        fake_cls = make_standard_downloader("sample", "fake")
        self.assertEqual(str(info_cls), "sample_info")
        self.assertEqual(str(fake_cls), "sample_fake")
        self.assertEqual(info_cls.provider, "sample")
        self.assertEqual(fake_cls.provider, "sample")

    def test_provider_settings_subclasses_parse_config_directly(self):
        base = Settings()
        archive_cfg = ArchiveProviderSettings(base, {"locations": {"archive_dl_folder": "custom/archives"}})
        self.assertEqual(archive_cfg.archive_dl_folder, "custom/archives")

        torrent_cfg = TorrentProviderSettings(base, {"locations": {"torrent_dl_folder": "custom/torrents"}})
        self.assertEqual(torrent_cfg.torrent_dl_folder, "custom/torrents")

        dl_cfg = DownloadProviderSettings(
            base, {"locations": {"archive_dl_folder": "a", "torrent_dl_folder": "t"}}
        )
        self.assertEqual((dl_cfg.archive_dl_folder, dl_cfg.torrent_dl_folder), ("a", "t"))

        panda_cfg = PandaSettings(
            base,
            {
                "general": {"use_ex_for_fjord": True, "maximum_gp_cost_for_dls": 100},
                "api": {"concurrent_limit": 2},
                "locations": {"hath_dl_folder": "hath/dir"},
            },
        )
        self.assertTrue(panda_cfg.use_ex_for_fjord)
        self.assertEqual(panda_cfg.maximum_gp_cost_for_dls, 100)
        self.assertEqual(panda_cfg.api_concurrent_limit, 2)
        self.assertEqual(panda_cfg.hath_dl_folder, "hath/dir")

    def test_custom_provider_settings_delegate_to_pydantic_models(self):
        base = Settings()

        panda = PandaSettings(base, {"general": {"use_ex_for_fjord": True}, "api": {"wait_limit": "7.5"}})
        self.assertIsInstance(panda.to_pydantic(), PandaProviderConfig)
        self.assertTrue(panda.config_model.general.use_ex_for_fjord)
        self.assertEqual(panda.api_wait_limit, 7.5)
        self.assertNotIn("use_ex_for_fjord", vars(panda))
        self.assertNotIn("api_wait_limit", vars(panda))
        panda.use_ex_for_fjord = False
        self.assertFalse(panda.config_model.general.use_ex_for_fjord)
        with self.assertRaises(ValidationError):
            panda.api_concurrent_limit = "not_an_int"  # type: ignore[assignment]

        chaika = ChaikaSettings(base, {"general": {"metadata_only": "yes"}})
        self.assertIsInstance(chaika.to_pydantic(), ChaikaProviderConfig)
        self.assertTrue(chaika.metadata_only)
        self.assertTrue(chaika.config_model.general.metadata_only)
        self.assertEqual(chaika.url, "https://panda.chaika.moe/")

        fakku = FakkuSettings(base, {"general": {"get_posted_date_from_feed": True}})
        self.assertIsInstance(fakku.to_pydantic(), FakkuProviderConfig)
        self.assertTrue(fakku.get_posted_date_from_feed)

        mega = MegaSettings(base, {"general": {"extra_megadl_arguments": "--no-progress|--speed-limit=100"}})
        self.assertIsInstance(mega.to_pydantic(), MegaProviderConfig)
        self.assertEqual(mega.extra_megadl_arguments, ["--no-progress", "--speed-limit=100"])
        mega_empty = MegaSettings(base, {"general": {"extra_megadl_arguments": ""}})
        self.assertEqual(mega_empty.extra_megadl_arguments, [])

        mirror = DoujinshiMirrorSettings(base, {"general": {"url": "  https://mirror.test/  "}})
        self.assertIsInstance(mirror.to_pydantic(), DoujinshiMirrorProviderConfig)
        self.assertEqual(mirror.url, "https://mirror.test/")
        self.assertEqual(mirror.wait_timer, 1.0)

    def test_provider_settings_patch_deepcopy_and_serialization(self):
        base = Settings(load_from_disk=False)
        mirror = DoujinshiMirrorSettings(base, {"general": {"url": "https://orig.test/"}})
        base.providers = {"doujinshi_mirror": mirror}

        # Nested mock.patch.object (with and without create=True) restores the original value cleanly on exit.
        with mock.patch.object(mirror, "url", "https://outer.test/"):
            self.assertEqual(mirror.url, "https://outer.test/")
            with mock.patch.object(mirror, "url", "https://inner.test/", create=True):
                self.assertEqual(mirror.url, "https://inner.test/")
            self.assertEqual(mirror.url, "https://outer.test/")
        self.assertEqual(mirror.url, "https://orig.test/")

        # deepcopy isolates the backing Pydantic config_model.
        cloned = copy.deepcopy(base)
        cloned.providers["doujinshi_mirror"].url = "https://clone.test/"
        self.assertEqual(base.providers["doujinshi_mirror"].url, "https://orig.test/")

        # Serialization emits flattened attributes without internal config_model/_prev_values.
        data = serialize_settings_options(cloned, base_settings=base)
        self.assertEqual(data["providers"]["doujinshi_mirror"], {"url": "https://clone.test/"})
        self.assertNotIn("config_model", data["providers"]["doujinshi_mirror"])
        self.assertNotIn("_prev_values", data["providers"]["doujinshi_mirror"])

        hydrated = deserialize_settings_options(base, data)
        self.assertEqual(hydrated.providers["doujinshi_mirror"].url, "https://clone.test/")
        self.assertEqual(base.providers["doujinshi_mirror"].url, "https://orig.test/")


class StatelessUrlMatchingTests(SimpleTestCase):
    def test_match_gallery_url_does_not_instantiate_parsers_or_downloaders(self):
        ctx = settings.PROVIDER_CONTEXT
        crawler_settings = settings.CRAWLER_SETTINGS

        with (
            mock.patch.object(BaseParser, "__init__", side_effect=AssertionError("Parser must not be instantiated")),
            mock.patch.object(
                BaseDownloader, "__init__", side_effect=AssertionError("Downloader must not be instantiated")
            ),
        ):
            self.assertEqual(ctx.match_gallery_url("", crawler_settings), [])
            self.assertIsNone(ctx.match_first_gallery_url("plain title query", crawler_settings))
            self.assertEqual(
                ctx.match_first_gallery_url("https://e-hentai.org/g/12345/abcdef1234/", crawler_settings),
                ("12345", "panda"),
            )
            self.assertEqual(
                ctx.match_first_gallery_url("https://nhentai.net/g/424242/", crawler_settings),
                ("nh-424242", "nhentai"),
            )
            self.assertEqual(
                ctx.match_first_gallery_url("https://doujin.io/manga/123/my-slug", crawler_settings),
                ("123/my-slug", "j18"),
            )
            self.assertEqual(
                ctx.match_first_gallery_url("https://www.doujinshi.org/book/9876/", crawler_settings),
                ("mugi-B9876", "doujinshi_mirror"),
            )

    def test_doujinshi_mirror_dynamic_url_matching(self):
        ctx = settings.PROVIDER_CONTEXT
        own_settings = settings.CRAWLER_SETTINGS.providers["doujinshi_mirror"]
        with mock.patch.object(own_settings, "url", "https://mirror.example.org/"):
            self.assertEqual(
                ctx.match_first_gallery_url("https://mirror.example.org/#/book/555", settings.CRAWLER_SETTINGS),
                ("mugi-B555", "doujinshi_mirror"),
            )


class BaseParserTemplateMethodTests(TestCase):
    def test_default_crawl_urls_filters_dedupes_skips_existing_and_dispatches(self):
        Gallery.objects.create(gid="100", provider="dummy", title="Existing", dl_type="info")

        crawler_settings = Settings()
        crawler_settings.providers["dummy"] = ProviderSettings(crawler_settings, {})
        parser = _DummyParser(crawler_settings)
        # Provide a truthy downloader entry so crawl_urls proceeds.
        parser.downloaders = [(mock.MagicMock(), 1)]

        parser.crawl_urls(
            [
                "https://unrelated.example/g/999",
                "https://dummy.example/g/100",  # exists in DB -> discarded
                "https://dummy.example/g/200",  # new
                "https://dummy.example/g/200",  # duplicate
            ]
        )

        self.assertEqual(parser.fetched_urls, ["https://dummy.example/g/200"])
        self.assertEqual([g.gid for g in parser.dispatched], ["200"])
