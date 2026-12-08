from datetime import timedelta

import django.utils.timezone as django_tz
from django.test import TestCase

from viewer.models import Category, Gallery, Provider, Tag, WantedGallery
from viewer.services.wanted_matching import GalleryTags, WantedTagRules


class WantedMatchingDirectionsAgreeTest(TestCase):
    """Gallery -> rules and rule -> galleries must agree on every (rule, gallery) pair."""

    galleries: dict[str, Gallery]
    rules: dict[str, WantedGallery]

    @classmethod
    def setUpTestData(cls):
        now = django_tz.now()
        english = Tag.objects.create(scope="language", name="english")
        japanese = Tag.objects.create(scope="language", name="japanese")
        artist_a = Tag.objects.create(scope="artist", name="a")
        artist_b = Tag.objects.create(scope="artist", name="b")
        manga = Category.objects.create(name="Manga", slug="manga")
        panda, _ = Provider.objects.get_or_create(slug="panda", defaults={"name": "panda"})
        fakku, _ = Provider.objects.get_or_create(slug="fakku", defaults={"name": "fakku"})

        def gallery(gid: str, tags: list[Tag], **fields) -> Gallery:
            values = {
                "title": "Alpha Story [English]",
                "title_jpn": "",
                "category": "Manga",
                "filecount": 20,
                "provider": "panda",
                "posted": now - timedelta(days=30),
            }
            values.update(fields)
            g = Gallery.objects.create(gid=gid, **values)
            g.tags.set(tags)
            return g

        cls.galleries = {
            "full": gallery("1", [english, artist_a], title_jpn="アルファ"),
            "no_category": gallery("2", [english], title="Alpha Beta", category=""),
            "null_category": gallery("3", [english], category=None),
            "no_filecount": gallery("4", [english], filecount=None, category="Doujinshi"),
            "zero_filecount": gallery("5", [english], filecount=0),
            "no_title": gallery("6", [english], title="", title_jpn=""),
            "jpn_title_only": gallery("7", [english], title="", title_jpn="Alpha ジェイ"),
            "recent": gallery("8", [english], posted=now - timedelta(hours=1)),
            "no_posted": gallery("9", [english], posted=None),
            "two_artists": gallery("10", [english, artist_a, artist_b]),
            "no_language": gallery("11", [artist_a]),
            "other_language": gallery("12", [japanese, artist_a]),
            "fakku": gallery("13", [english], provider="fakku"),
            "big": gallery("14", [english], filecount=200),
        }

        def rule(name: str, wanted_tags=(), unwanted_tags=(), categories=(), wanted_providers=(),
                 unwanted_providers=(), **fields) -> WantedGallery:
            w = WantedGallery.objects.create(title=name, **fields)
            w.wanted_tags.set(wanted_tags)
            w.unwanted_tags.set(unwanted_tags)
            w.categories.set(categories)
            w.wanted_providers.set(wanted_providers)
            w.unwanted_providers.set(unwanted_providers)
            return w

        cls.rules = {
            "everything": rule("everything"),
            "search_like": rule("search_like", search_title="alpha story"),
            "search_regex": rule("search_regex", search_title="^Alpha", regexp_search_title=True),
            "search_regex_lowercase": rule("search_regex_lowercase", search_title="^alpha", regexp_search_title=True),
            "search_iregex": rule(
                "search_iregex", search_title="^alpha", regexp_search_title=True, regexp_search_title_icase=True
            ),
            "search_regex_empty": rule("search_regex_empty", search_title="^$", regexp_search_title=True),
            "unwanted_like": rule("unwanted_like", unwanted_title="beta"),
            "unwanted_regex_empty": rule("unwanted_regex_empty", unwanted_title="^$", regexp_unwanted_title=True),
            "unwanted_jpn": rule("unwanted_jpn", unwanted_title="ジェイ"),
            "category": rule("category", category="manga"),
            "categories": rule("categories", categories=[manga]),
            "pages_between": rule("pages_between", wanted_page_count_lower=10, wanted_page_count_upper=25),
            "pages_upper": rule("pages_upper", wanted_page_count_upper=5),
            "pages_lower": rule("pages_lower", wanted_page_count_lower=100),
            "wanted_provider": rule("wanted_provider", wanted_providers=[panda]),
            "unwanted_provider": rule("unwanted_provider", unwanted_providers=[fakku]),
            "wait": rule("wait", wait_for_time=timedelta(days=7)),
            "tags": rule("tags", wanted_tags=[english, artist_a]),
            "accept_if_none": rule(
                "accept_if_none", wanted_tags=[english, artist_a], wanted_tags_accept_if_none_scope="language"
            ),
            "exclusive": rule("exclusive", wanted_tags=[artist_a], wanted_tags_exclusive_scope=True),
            "exclusive_named": rule(
                "exclusive_named",
                wanted_tags=[artist_a, english],
                wanted_tags_exclusive_scope=True,
                exclusive_scope_name="language",
            ),
            "accept_if_none_exclusive": rule(
                "accept_if_none_exclusive",
                wanted_tags=[english, artist_a],
                wanted_tags_accept_if_none_scope="language",
                wanted_tags_exclusive_scope=True,
            ),
            "unwanted_tags": rule("unwanted_tags", unwanted_tags=[artist_b]),
        }

    def rule_to_galleries(self, wanted: WantedGallery) -> set[str]:
        found = {g.pk for g in wanted.get_matching_galleries()}
        return {name for name, g in self.galleries.items() if g.pk in found}

    def gallery_to_rules(self, wanted: WantedGallery) -> set[str]:
        return {
            name
            for name, g in self.galleries.items()
            if g.match_against_wanted_galleries(WantedGallery.objects.filter(pk=wanted.pk), skip_already_found=False)
        }

    def test_both_directions_agree(self) -> None:
        for rule_name, wanted in self.rules.items():
            with self.subTest(rule=rule_name):
                self.assertEqual(self.rule_to_galleries(wanted), self.gallery_to_rules(wanted))

    def test_expected_matches(self) -> None:
        all_galleries = set(self.galleries)
        no_title = {"no_title"}
        expected = {
            "everything": all_galleries,
            "search_like": all_galleries - no_title - {"no_category", "jpn_title_only"},
            "search_regex": all_galleries - no_title,
            "search_regex_lowercase": set(),
            "search_iregex": all_galleries - no_title,
            # Empty titles count as missing: they neither match a search title nor an unwanted title.
            "search_regex_empty": set(),
            "unwanted_like": all_galleries - {"no_category"},
            "unwanted_regex_empty": all_galleries,
            "unwanted_jpn": all_galleries - {"jpn_title_only"},
            # A gallery without a category, file count, provider or posted date isn't rejected on it.
            "category": all_galleries - {"no_filecount"},
            "categories": all_galleries - {"no_filecount"},
            "pages_between": all_galleries - {"big"},
            "pages_upper": {"no_filecount", "zero_filecount"},
            "pages_lower": {"no_filecount", "zero_filecount", "big"},
            "wanted_provider": all_galleries - {"fakku"},
            "unwanted_provider": all_galleries - {"fakku"},
            "wait": all_galleries - {"recent"},
            "tags": {"full", "two_artists"},
            "accept_if_none": {"full", "two_artists", "no_language"},
            "exclusive": {"full", "no_language", "other_language"},
            "exclusive_named": {"full", "two_artists"},
            "accept_if_none_exclusive": {"full", "no_language"},
            "unwanted_tags": all_galleries - {"two_artists"},
        }
        for rule_name, wanted in self.rules.items():
            with self.subTest(rule=rule_name):
                self.assertEqual(self.rule_to_galleries(wanted), expected[rule_name])

    def test_rule_to_galleries_skips_already_found_and_unusable_galleries(self) -> None:
        wanted = self.rules["tags"]
        wanted.foundgallery_set.create(gallery=self.galleries["full"])
        self.galleries["two_artists"].status = Gallery.StatusChoices.DELETED
        self.galleries["two_artists"].save()

        self.assertEqual(wanted.get_matching_galleries(), [])

    def test_provider_filter(self) -> None:
        wanted = self.rules["everything"]

        self.assertEqual(
            [g.pk for g in wanted.get_matching_galleries(provider_filter="fakku")], [self.galleries["fakku"].pk]
        )


class WantedTagRulesTest(TestCase):
    def test_accept_if_none_needs_every_other_wanted_tag(self) -> None:
        rules = WantedTagRules(
            wanted_tags=frozenset({"language:english", "artist:a"}),
            unwanted_tags=frozenset(),
            accept_if_none_scope="language",
        )

        self.assertTrue(rules.accepts(GalleryTags(["artist:a"])))
        self.assertFalse(rules.accepts(GalleryTags(["artist:b"])))
        self.assertFalse(rules.accepts(GalleryTags(["artist:a", "language:japanese"])))

    def test_exclusive_scope_only_counts_scopes_of_found_wanted_tags(self) -> None:
        rules = WantedTagRules(
            wanted_tags=frozenset({"artist:a"}), unwanted_tags=frozenset(), exclusive_scope=True
        )

        self.assertTrue(rules.accepts(GalleryTags(["artist:a", "parody:x", "parody:y"])))
        self.assertFalse(rules.accepts(GalleryTags(["artist:a", "artist:b"])))
