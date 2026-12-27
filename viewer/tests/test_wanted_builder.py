from datetime import timedelta
import json
from typing import cast

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
import django.utils.timezone as django_tz

from viewer.models import (
    Archive,
    ArchiveGroup,
    ArchiveGroupEntry,
    ArchiveTag,
    BanRule,
    Category,
    Gallery,
    Provider,
    Tag,
    WantedGallery,
)
from viewer.services.ban_rules import clear_cache as clear_ban_rules_cache
from viewer.services.wanted_builder import (
    create_wanted_galleries_from_builder,
    discover_taste_gaps,
    explore_tastes,
    load_facet_page,
    seed_from_object,
    suggest_items,
)
from viewer.tests.factories import ArchiveFactory, GalleryFactory, TagFactory
from viewer.tests.support import make_user


class WantedBuilderTests(TestCase):
    staff: User
    plain_user: User
    viewer_user: User
    adder_user: User
    changer_user: User
    prov_panda: Provider
    prov_fakku: Provider
    cat_doujin: Category
    cat_manga: Category
    tag_artist_alpha: Tag
    tag_artist_beta: Tag
    tag_artist_gamma: Tag
    tag_group_circle: Tag
    tag_lang_en: Tag
    tag_lang_cn: Tag
    tag_glasses: Tag
    tag_guro: Tag
    g1: Gallery
    g2: Gallery
    g3: Gallery
    g4: Gallery
    g5: Gallery
    a1: Archive
    a2: Archive
    a3: Archive
    fav_group: ArchiveGroup
    existing_wg: WantedGallery

    @classmethod
    def setUpTestData(cls) -> None:
        cls.staff = make_user("wb_staff", staff=True, superuser=True)
        cls.plain_user = make_user("wb_plain")
        cls.viewer_user = make_user("wb_viewer", "viewer.view_wantedgallery")
        cls.adder_user = make_user("wb_adder", "viewer.add_wantedgallery")
        cls.changer_user = make_user("wb_changer", "viewer.change_wantedgallery")

        cls.prov_panda = Provider.objects.create(slug="panda", name="Panda")
        cls.prov_fakku = Provider.objects.create(slug="fakku", name="Fakku")
        cls.cat_doujin = Category.objects.create(name="Doujinshi")
        cls.cat_manga = Category.objects.create(name="Manga")

        cls.tag_artist_alpha = cast(Tag, TagFactory(scope="artist", name="alpha"))
        cls.tag_artist_beta = cast(Tag, TagFactory(scope="artist", name="beta"))
        cls.tag_artist_gamma = cast(Tag, TagFactory(scope="artist", name="gamma"))
        cls.tag_group_circle = cast(Tag, TagFactory(scope="group", name="moonlight"))
        cls.tag_lang_en = cast(Tag, TagFactory(scope="language", name="english"))
        cls.tag_lang_cn = cast(Tag, TagFactory(scope="language", name="chinese"))
        cls.tag_glasses = cast(Tag, TagFactory(scope="female", name="glasses"))
        cls.tag_guro = cast(Tag, TagFactory(scope="female", name="guro"))

        now = django_tz.now()

        # g1: owned by artist:alpha, english, glasses, good uploader
        cls.g1 = cast(
            Gallery,
            GalleryFactory(
                gid="2001",
                title="Alpha Summer Story",
                provider="panda",
                category="Doujinshi",
                filecount=36,
                rating=4.6,
                uploader="good_uploader",
                posted=now - timedelta(days=5),
            ),
        )
        cls.g1.tags.add(cls.tag_artist_alpha, cls.tag_group_circle, cls.tag_lang_en, cls.tag_glasses)
        cls.a1 = cast(Archive, ArchiveFactory(gallery=cls.g1, title="Alpha Summer Story", filecount=36))
        ArchiveTag.objects.bulk_create(
            [
                ArchiveTag(archive=cls.a1, tag=t)
                for t in (cls.tag_artist_alpha, cls.tag_group_circle, cls.tag_lang_en, cls.tag_glasses)
            ]
        )

        # g2: owned by artist:alpha, english, fakku
        cls.g2 = cast(
            Gallery,
            GalleryFactory(
                gid="2002",
                title="Alpha Winter Tales",
                provider="fakku",
                category="Manga",
                filecount=24,
                rating=4.8,
                uploader="good_uploader",
                posted=now - timedelta(days=10),
            ),
        )
        cls.g2.tags.add(cls.tag_artist_alpha, cls.tag_lang_en)
        cls.a2 = cast(Archive, ArchiveFactory(gallery=cls.g2, title="Alpha Winter Tales", filecount=24))
        ArchiveTag.objects.bulk_create(
            [ArchiveTag(archive=cls.a2, tag=t) for t in (cls.tag_artist_alpha, cls.tag_lang_en)]
        )

        # g3: owned by artist:beta (already watched by existing_wg)
        cls.g3 = cast(
            Gallery,
            GalleryFactory(
                gid="2003",
                title="Beta Chronicle",
                provider="panda",
                category="Doujinshi",
                filecount=48,
                rating=4.2,
                uploader="good_uploader",
                posted=now - timedelta(days=3),
            ),
        )
        cls.g3.tags.add(cls.tag_artist_beta, cls.tag_lang_en, cls.tag_glasses)
        cls.a3 = cast(Archive, ArchiveFactory(gallery=cls.g3, title="Beta Chronicle", filecount=48))
        ArchiveTag.objects.bulk_create(
            [ArchiveTag(archive=cls.a3, tag=t) for t in (cls.tag_artist_beta, cls.tag_lang_en, cls.tag_glasses)]
        )

        # g4: unarchived gallery by artist:alpha in chinese with guro from spam_uploader
        cls.g4 = cast(
            Gallery,
            GalleryFactory(
                gid="2004",
                title="Alpha Dark Chinese",
                provider="panda",
                category="Doujinshi",
                filecount=30,
                rating=3.0,
                uploader="spam_uploader",
                posted=now - timedelta(days=2),
            ),
        )
        cls.g4.tags.add(cls.tag_artist_alpha, cls.tag_lang_cn, cls.tag_guro)

        # g5: second unarchived gallery by artist:alpha in chinese from spam_uploader (so skip_rate >= 75%)
        cls.g5 = cast(
            Gallery,
            GalleryFactory(
                gid="2005",
                title="Alpha Extra Chinese",
                provider="panda",
                category="Doujinshi",
                filecount=28,
                rating=3.1,
                uploader="spam_uploader",
                posted=now - timedelta(days=1),
            ),
        )
        cls.g5.tags.add(cls.tag_artist_alpha, cls.tag_lang_cn)

        cls.fav_group = ArchiveGroup.objects.create(title="My Favorites", group_type=ArchiveGroup.GroupType.STATIC)
        ArchiveGroupEntry.objects.create(archive_group=cls.fav_group, archive=cls.a1, position=1)

        cls.existing_wg = WantedGallery.objects.create(
            title="Watch Beta English",
            should_search=True,
            keep_searching=True,
            found=False,
        )
        cls.existing_wg.wanted_tags.add(cls.tag_artist_beta, cls.tag_lang_en)

    def tearDown(self) -> None:
        clear_ban_rules_cache()

    def test_explore_facets_and_drill_down(self) -> None:
        res = explore_tastes({"scope": "archives"}, user=self.staff)
        self.assertTrue(res["valid"])
        self.assertEqual(res["corpus"]["count"], 3)
        self.assertEqual(res["impact"]["matching_total"], 5)
        self.assertEqual(res["impact"]["owned_count"], 3)
        self.assertEqual(res["impact"]["missing_count"], 2)

        artist_map = {a["tag"]: a for a in res["facets"]["artists"]}
        self.assertIn("artist:alpha", artist_map)
        self.assertEqual(artist_map["artist:alpha"]["count"], 2)
        self.assertEqual(artist_map["artist:alpha"]["watched_count"], 0)
        self.assertEqual(artist_map["artist:alpha"]["missing_count"], 2)
        self.assertEqual(artist_map["artist:beta"]["watched_count"], 1)

        # Now drill down: like artist:alpha, avoid chinese & spam_uploader
        drilled = explore_tastes(
            {
                "scope": "galleries",
                "wanted_tags": ["artist:alpha"],
                "unwanted_tags": ["language:chinese"],
                "unwanted_uploaders": ["spam_uploader"],
            },
            user=self.staff,
        )
        self.assertTrue(drilled["valid"])
        self.assertEqual(drilled["impact"]["matching_total"], 2)
        self.assertEqual(drilled["impact"]["owned_count"], 2)
        self.assertEqual(drilled["impact"]["missing_count"], 0)
        self.assertEqual(drilled["compiled"]["match_expression"], '*:* AND NOT uploader:"spam_uploader"')

    def test_explore_archive_group_and_min_rating_scope(self) -> None:
        res = explore_tastes(
            {
                "scope": "archives",
                "archive_group_id": self.fav_group.pk,
                "archive_min_rating": 4.5,
            },
            user=self.staff,
        )
        self.assertTrue(res["valid"])
        self.assertEqual(res["corpus"]["count"], 1)
        self.assertEqual([a["tag"] for a in res["facets"]["artists"]], ["artist:alpha"])

    def test_overlap_detection_with_existing_wanted(self) -> None:
        res = explore_tastes(
            {"wanted_tags": ["artist:beta", "language:english"]},
            user=self.staff,
        )
        self.assertTrue(res["valid"])
        self.assertEqual(len(res["overlaps"]), 1)
        self.assertEqual(res["overlaps"][0]["id"], self.existing_wg.pk)
        self.assertEqual(res["overlaps"][0]["severity"], "exact")

    def test_multi_artist_suggestion_and_split_strategy(self) -> None:
        single = explore_tastes(
            {"wanted_tags": ["artist:alpha", "artist:beta", "language:english"], "strategy": "single"},
            user=self.staff,
        )
        self.assertTrue(single["valid"])
        self.assertEqual(single["impact"]["matching_total"], 0)
        sug_ids = [s["id"] for s in single["suggestions"]]
        self.assertIn("split-artists", sug_ids)

        split = explore_tastes(
            {"wanted_tags": ["artist:alpha", "artist:beta", "language:english"], "strategy": "split_by_artist"},
            user=self.staff,
        )
        self.assertTrue(split["valid"])
        # In split mode, explorer previews union of both artists
        self.assertEqual(split["impact"]["matching_total"], 3)
        self.assertEqual(split["compiled"]["rule_count"], 2)
        rules_by_tag = {r["primary_tag"]: r for r in split["compiled"]["rules"]}
        self.assertFalse(rules_by_tag["artist:alpha"]["already_watched"])
        self.assertTrue(rules_by_tag["artist:beta"]["already_watched"])

    def test_discover_taste_gaps_and_avoid_candidates(self) -> None:
        gaps = discover_taste_gaps(user=self.staff)
        self.assertEqual(gaps["summary"]["total_archives"], 3)
        self.assertEqual(gaps["summary"]["top_artists_total"], 2)
        self.assertEqual(gaps["summary"]["top_artists_watched"], 1)

        unwatched_artist_tags = [x["tag"] for x in gaps["unwatched_artists"]]
        self.assertEqual(unwatched_artist_tags, ["artist:alpha"])
        self.assertEqual(gaps["unwatched_artists"][0]["top_languages"], ["language:english"])
        self.assertEqual(gaps["unwatched_artists"][0]["missing_count"], 2)

        avoid_tag_names = [x["tag"] for x in gaps["avoid_tags"]]
        self.assertIn("language:chinese", avoid_tag_names)
        avoid_up_names = [x["uploader"] for x in gaps["avoid_uploaders"]]
        self.assertIn("spam_uploader", avoid_up_names)

    def test_seed_from_archive_gallery_and_wanted(self) -> None:
        arch_seed = seed_from_object("archive", self.a1.pk)
        self.assertTrue(arch_seed["valid"])
        self.assertIn("artist:alpha", arch_seed["seed"]["wanted_tags"])
        self.assertIn("language:english", arch_seed["seed"]["wanted_tags"])
        self.assertIn("female:glasses", arch_seed["extra_tags"])

        gal_seed = seed_from_object("gallery", self.g2.pk)
        self.assertTrue(gal_seed["valid"])
        self.assertEqual(gal_seed["seed"]["wanted_providers"], ["fakku"])
        self.assertEqual(gal_seed["seed"]["wanted_categories"], ["Manga"])

        wg_seed = seed_from_object("wanted", self.existing_wg.pk, mode="edit")
        self.assertTrue(wg_seed["valid"])
        self.assertEqual(wg_seed["seed"]["editing_wanted_id"], self.existing_wg.pk)
        self.assertEqual(wg_seed["seed"]["title"], "Watch Beta English")

    def test_suggest_items(self) -> None:
        res = suggest_items("alpha", kind="all")
        self.assertTrue(any(t["tag"] == "artist:alpha" for t in res["tags"]))

        up_res = suggest_items("spam", kind="uploaders")
        self.assertEqual([u["value"] for u in up_res["uploaders"]], ["spam_uploader"])

        wg_res = suggest_items("Beta", kind="wanted")
        self.assertEqual([w["id"] for w in wg_res["wanted"]], [self.existing_wg.pk])

    def test_create_single_and_batch_and_update(self) -> None:
        # 1. Single create
        res = create_wanted_galleries_from_builder(
            {
                "wanted_tags": ["artist:alpha", "language:english"],
                "unwanted_tags": ["female:guro", "language:chinese"],
                "wanted_providers": ["panda"],
                "wanted_categories": ["Doujinshi"],
                "wanted_page_count_lower": 16,
                "wanted_page_count_upper": 120,
                "wait_for_time": "12h",
                "add_to_archive_group_id": self.fav_group.pk,
            },
            user=self.adder_user,
        )
        self.assertTrue(res["success"])
        self.assertEqual(len(res["created"]), 1)
        wg = WantedGallery.objects.get(pk=res["created"][0]["id"])
        self.assertEqual(wg.title, "alpha [english]")
        self.assertEqual(set(wg.wanted_tags_list()), {"artist:alpha", "language:english"})
        self.assertEqual(set(wg.unwanted_tags_list()), {"female:guro", "language:chinese"})
        self.assertEqual(list(wg.wanted_providers.values_list("slug", flat=True)), ["panda"])
        self.assertEqual(list(wg.categories.values_list("name", flat=True)), ["Doujinshi"])
        self.assertEqual(wg.wanted_page_count_lower, 16)
        self.assertEqual(wg.wanted_page_count_upper, 120)
        self.assertEqual(wg.wait_for_time, timedelta(hours=12))
        self.assertEqual(wg.add_to_archive_group_id, self.fav_group.pk)

        # 2. Batch split_by_artist skipping already watched (alpha and beta are now watched; gamma is new)
        batch = create_wanted_galleries_from_builder(
            {
                "wanted_tags": ["artist:alpha", "artist:beta", "artist:gamma", "language:english"],
                "strategy": "split_by_artist",
                "skip_already_watched": True,
            },
            user=self.adder_user,
        )
        self.assertTrue(batch["success"])
        self.assertEqual(len(batch["created"]), 1)
        self.assertEqual(len(batch["skipped"]), 2)
        created_gamma = WantedGallery.objects.get(pk=batch["created"][0]["id"])
        self.assertEqual(set(created_gamma.wanted_tags_list()), {"artist:gamma", "language:english"})

        # 3. Update existing WantedGallery
        upd = create_wanted_galleries_from_builder(
            {
                "mode": "update",
                "editing_wanted_id": self.existing_wg.pk,
                "title": "Watch Beta Refined",
                "wanted_tags": ["artist:beta", "language:english"],
                "unwanted_tags": ["female:guro"],
            },
            user=self.changer_user,
        )
        self.assertTrue(upd["success"])
        self.existing_wg.refresh_from_db()
        self.assertEqual(self.existing_wg.title, "Watch Beta Refined")
        self.assertEqual(set(self.existing_wg.unwanted_tags_list()), {"female:guro"})

    @override_settings(ES_MATCH_ENABLED=False)
    def test_uploader_rule_blocked_when_es_match_disabled(self) -> None:
        res = create_wanted_galleries_from_builder(
            {
                "wanted_tags": ["artist:alpha"],
                "unwanted_uploaders": ["spam_uploader"],
            },
            user=self.adder_user,
        )
        self.assertFalse(res["success"])
        self.assertEqual(res.get("code"), "es_match_disabled")

    @override_settings(ES_MATCH_ENABLED=True)
    def test_uploader_and_or_expression_compile_when_es_match_enabled(self) -> None:
        res = create_wanted_galleries_from_builder(
            {
                "wanted_tags": ["artist:alpha", "artist:gamma", "language:english"],
                "unwanted_uploaders": ["spam_uploader"],
                "strategy": "or_expression",
            },
            user=self.adder_user,
        )
        self.assertTrue(res["success"])
        wg = WantedGallery.objects.get(pk=res["created"][0]["id"])
        self.assertEqual(wg.wanted_tags_list(), ["language:english"])
        self.assertIn('tags.full:"artist:alpha" OR tags.full:"artist:gamma"', wg.match_expression or "")
        self.assertIn('NOT uploader:"spam_uploader"', wg.match_expression or "")

    def test_http_views_and_permissions(self) -> None:
        page_url = reverse("viewer:wanted-builder")
        explore_url = reverse("viewer:api-wanted-builder-explore")
        gaps_url = reverse("viewer:api-wanted-builder-gaps")
        suggest_url = reverse("viewer:api-wanted-builder-suggest")
        seed_url = reverse("viewer:api-wanted-builder-seed")
        create_url = reverse("viewer:api-wanted-builder-create")
        ban_url = reverse("viewer:api-wanted-builder-ban-uploader")

        # Anonymous redirected / 403
        self.assertEqual(self.client.get(page_url).status_code, 302)
        self.assertEqual(self.client.post(explore_url, data="{}", content_type="application/json").status_code, 403)

        # Plain user without wanted permissions denied
        self.client.force_login(self.plain_user)
        self.assertEqual(self.client.get(page_url).status_code, 403)
        self.assertEqual(self.client.post(explore_url, data="{}", content_type="application/json").status_code, 403)

        # View-only user can explore/gaps/suggest/seed, cannot create
        self.client.force_login(self.viewer_user)
        resp_page = self.client.get(page_url + f"?from_archive={self.a1.pk}")
        self.assertEqual(resp_page.status_code, 200)
        self.assertContains(resp_page, "Wanted Gallery Builder")

        resp_explore = self.client.post(
            explore_url,
            data=json.dumps({"scope": "archives", "wanted_tags": ["artist:alpha"]}),
            content_type="application/json",
        )
        self.assertEqual(resp_explore.status_code, 200)
        self.assertTrue(resp_explore.json()["valid"])

        self.assertEqual(self.client.get(gaps_url).status_code, 200)
        self.assertEqual(self.client.get(suggest_url + "?q=alpha").status_code, 200)
        self.assertEqual(self.client.get(seed_url + f"?type=archive&id={self.a1.pk}").status_code, 200)

        resp_create_denied = self.client.post(
            create_url,
            data=json.dumps({"wanted_tags": ["artist:alpha"]}),
            content_type="application/json",
        )
        self.assertEqual(resp_create_denied.status_code, 403)
        self.assertEqual(
            self.client.post(ban_url, data=json.dumps({"uploaders": ["spam_uploader"]}), content_type="application/json").status_code,
            403,
        )

        # Adder user can create via API
        self.client.force_login(self.adder_user)
        resp_create = self.client.post(
            create_url,
            data=json.dumps({"wanted_tags": ["artist:gamma"]}),
            content_type="application/json",
        )
        self.assertEqual(resp_create.status_code, 200)
        self.assertTrue(resp_create.json()["success"])

        # Staff can add avoided uploader to Global Ban Filters
        self.client.force_login(self.staff)
        resp_ban = self.client.post(
            ban_url,
            data=json.dumps({"uploaders": ["spam_uploader"]}),
            content_type="application/json",
        )
        self.assertEqual(resp_ban.status_code, 200)
        self.assertTrue(resp_ban.json()["success"])
        self.assertTrue(BanRule.objects.filter(kind=BanRule.Kind.UPLOADER, value="spam_uploader").exists())

    def test_facet_pagination_and_hide_watched(self) -> None:
        # Page 1 of artists (limit=1) should return artist:alpha with has_more=True
        page1 = load_facet_page(
            {"scope": "archives", "facet": "artists", "offset": 0, "limit": 1},
            user=self.staff,
        )
        self.assertTrue(page1["valid"])
        self.assertEqual([x["tag"] for x in page1["items"]], ["artist:alpha"])
        self.assertTrue(page1["has_more"])

        # Page 2 (offset=1, limit=1) should return artist:beta with has_more=False
        page2 = load_facet_page(
            {"scope": "archives", "facet": "artists", "offset": 1, "limit": 1},
            user=self.staff,
        )
        self.assertTrue(page2["valid"])
        self.assertEqual([x["tag"] for x in page2["items"]], ["artist:beta"])
        self.assertFalse(page2["has_more"])

        # hide_watched=True should exclude artist:beta (watched by existing_wg)
        unwatched = load_facet_page(
            {"scope": "archives", "facet": "artists", "offset": 0, "limit": 10, "hide_watched": True},
            user=self.staff,
        )
        self.assertTrue(unwatched["valid"])
        self.assertEqual([x["tag"] for x in unwatched["items"]], ["artist:alpha"])
        self.assertFalse(unwatched["has_more"])

        # HTTP endpoint check + invalid facet check
        facet_url = reverse("viewer:api-wanted-builder-facet")
        self.client.force_login(self.viewer_user)
        resp = self.client.post(
            facet_url,
            data=json.dumps({"scope": "archives", "facet": "artists", "offset": 1, "limit": 1}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual([x["tag"] for x in resp.json()["items"]], ["artist:beta"])

        bad = self.client.post(
            facet_url,
            data=json.dumps({"facet": "unknown"}),
            content_type="application/json",
        )
        self.assertEqual(bad.status_code, 400)

        # Taste gaps pagination metadata
        gaps = discover_taste_gaps(user=self.staff, artists_offset=1)
        self.assertEqual(gaps["pagination"]["artists"]["offset"], 1)
        self.assertEqual(gaps["unwatched_artists"], [])
        self.assertFalse(gaps["pagination"]["artists"]["has_more"])
