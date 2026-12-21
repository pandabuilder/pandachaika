from datetime import timedelta
import json
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

import elasticsearch
from django.contrib.auth.models import Permission, User
from django.test import TestCase, override_settings
from django.urls import reverse
import django.utils.timezone as django_tz

from viewer.models import (
    BanRule,
    Category,
    FoundGallery,
    Gallery,
    GalleryMatch,
    Provider,
    Tag,
    WantedGallery,
)
from viewer.services.ban_rules import active_ban_rules, clear_cache, replace_ban_rules
from viewer.services.rule_preview import (
    preview_ban_filters,
    preview_wanted_gallery_rule,
)
from viewer.tests.factories import (
    ArchiveFactory,
    GalleryFactory,
    TagFactory,
    UserFactory,
)


class WantedGalleryDryRunPreviewTests(TestCase):
    staff: User
    normal_user: User
    collab_add: User
    collab_change: User
    prov_panda: Provider
    prov_fakku: Provider
    cat_doujin: Category
    cat_manga: Category
    tag_artist_a: Tag
    tag_artist_b: Tag
    tag_lang_en: Tag
    tag_lang_jp: Tag
    tag_bad: Tag
    g1: Gallery
    g2: Gallery
    g3: Gallery
    g4: Gallery
    g_deleted: Gallery
    url: str

    @classmethod
    def setUpTestData(cls) -> None:
        cls.staff = cast(User, UserFactory(username="staff_preview", is_staff=True))
        cls.normal_user = cast(User, UserFactory(username="plain_preview", is_staff=False))
        cls.collab_add = cast(User, UserFactory(username="collab_add", is_staff=False))
        cls.collab_add.user_permissions.add(Permission.objects.get(codename="add_wantedgallery"))
        cls.collab_change = cast(User, UserFactory(username="collab_change", is_staff=False))
        cls.collab_change.user_permissions.add(Permission.objects.get(codename="change_wantedgallery"))

        cls.prov_panda = Provider.objects.create(slug="panda", name="Panda")
        cls.prov_fakku = Provider.objects.create(slug="fakku", name="Fakku")
        cls.cat_doujin = Category.objects.create(name="Doujinshi")
        cls.cat_manga = Category.objects.create(name="Manga")

        cls.tag_artist_a = cast(Tag, TagFactory(scope="artist", name="alpha"))
        cls.tag_artist_b = cast(Tag, TagFactory(scope="artist", name="beta"))
        cls.tag_lang_en = cast(Tag, TagFactory(scope="language", name="english"))
        cls.tag_lang_jp = cast(Tag, TagFactory(scope="language", name="japanese"))
        cls.tag_bad = cast(Tag, TagFactory(scope="female", name="guro"))

        now = django_tz.now()
        cls.g1 = cast(
            Gallery,
            GalleryFactory(
                gid="1001",
                title="Alpha Summer Story",
                title_jpn="アルファ夏の物語",
                provider="panda",
                category="Doujinshi",
                filecount=32,
                uploader="up_alice",
                posted=now - timedelta(days=5),
            ),
        )
        cls.g1.tags.add(cls.tag_artist_a, cls.tag_lang_en)
        ArchiveFactory(gallery=cls.g1, title="Alpha Archive")

        cls.g2 = cast(
            Gallery,
            GalleryFactory(
                gid="1002",
                title="Alpha & Beta Collab [Uncensored]",
                title_jpn="コラボ作品",
                provider="panda",
                category="Doujinshi",
                filecount=80,
                uploader="up_bob",
                posted=now - timedelta(hours=2),
            ),
        )
        cls.g2.tags.add(cls.tag_artist_a, cls.tag_artist_b, cls.tag_lang_en)

        cls.g3 = cast(
            Gallery,
            GalleryFactory(
                gid="1003",
                title="Alpha Raw Release",
                title_jpn="",
                provider="fakku",
                category="Manga",
                filecount=20,
                uploader="up_alice",
                posted=now - timedelta(days=10),
            ),
        )
        cls.g3.tags.add(cls.tag_artist_a)  # no language tag at all

        cls.g4 = cast(
            Gallery,
            GalleryFactory(
                gid="1004",
                title="Alpha Dark Side",
                title_jpn="",
                provider="panda",
                category="Doujinshi",
                filecount=40,
                uploader="up_charlie",
                posted=now - timedelta(days=3),
            ),
        )
        cls.g4.tags.add(cls.tag_artist_a, cls.tag_lang_jp, cls.tag_bad)

        # Deleted gallery must never be matched by dry-run
        cls.g_deleted = cast(
            Gallery,
            GalleryFactory(
                gid="1005",
                title="Alpha Deleted Story",
                provider="panda",
                category="Doujinshi",
                filecount=30,
                status=Gallery.StatusChoices.DELETED,
            ),
        )
        cls.g_deleted.tags.add(cls.tag_artist_a, cls.tag_lang_en)

        cls.url = reverse("viewer:api-wanted-gallery-preview")

    def test_permissions_and_methods(self) -> None:
        resp = self.client.post(self.url, data=json.dumps({}), content_type="application/json")
        self.assertEqual(resp.status_code, 403)

        self.client.force_login(self.normal_user)
        resp = self.client.post(self.url, data=json.dumps({}), content_type="application/json")
        self.assertEqual(resp.status_code, 403)

        self.client.force_login(self.collab_add)
        resp = self.client.get(self.url)
        self.assertEqual(resp.status_code, 405)

        resp = self.client.post(self.url, data=json.dumps({"search_title": "Summer"}), content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["valid"])
        self.assertEqual(resp.json()["count"], 1)

        self.client.force_login(self.collab_change)
        resp = self.client.post(self.url, data=json.dumps({"search_title": "Summer"}), content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["count"], 1)

        self.client.force_login(self.staff)
        resp = self.client.post(self.url, data="not-json", content_type="application/json")
        self.assertEqual(resp.status_code, 400)
        resp = self.client.post(self.url, data=json.dumps([1, 2]), content_type="application/json")
        self.assertEqual(resp.status_code, 400)

    def test_title_spaced_search_and_regexp(self) -> None:
        res = preview_wanted_gallery_rule({"search_title": "alpha story"})
        self.assertTrue(res["valid"])
        self.assertEqual(res["count"], 1)
        self.assertEqual([s["id"] for s in res["sample"]], [self.g1.pk])
        self.assertEqual(res["sample"][0]["archive_count"], 1)

        # Matches Japanese title too
        res_jpn = preview_wanted_gallery_rule({"search_title": "コラボ"})
        self.assertEqual(res_jpn["count"], 1)
        self.assertEqual([s["id"] for s in res_jpn["sample"]], [self.g2.pk])

        # Regex case-sensitive vs case-insensitive
        res_re_case = preview_wanted_gallery_rule(
            {"search_title": "^alpha", "regexp_search_title": True, "regexp_search_title_icase": False}
        )
        self.assertEqual(res_re_case["count"], 0)

        res_re_icase = preview_wanted_gallery_rule(
            {"search_title": "^alpha", "regexp_search_title": True, "regexp_search_title_icase": True}
        )
        self.assertEqual(res_re_icase["count"], 4)  # g_deleted excluded

        # Unwanted title excludes g2 while preserving NULL title_jpn (g4)
        res_unwanted = preview_wanted_gallery_rule(
            {"search_title": "Alpha", "unwanted_title": "Collab"}
        )
        self.assertEqual(res_unwanted["count"], 3)
        self.assertNotIn(self.g2.pk, [s["id"] for s in res_unwanted["sample"]])
        self.assertIn(self.g4.pk, [s["id"] for s in res_unwanted["sample"]])

        # Invalid regexp returns clean validation error
        res_bad_re = preview_wanted_gallery_rule(
            {"search_title": "[unclosed", "regexp_search_title": True}
        )
        self.assertFalse(res_bad_re["valid"])
        self.assertIn("regular expression", res_bad_re["error"])

    def test_tags_exclusive_scope_and_accept_if_none(self) -> None:
        # Basic wanted + unwanted tags (by PK and by string)
        res = preview_wanted_gallery_rule(
            {
                "wanted_tags": [str(self.tag_artist_a.pk)],
                "unwanted_tags": ["female:guro"],
            }
        )
        self.assertTrue(res["valid"])
        self.assertEqual(res["count"], 3)  # g1, g2, g3

        # Exclusive scope rejects g2 (which has 2 artist tags: alpha + beta)
        res_excl = preview_wanted_gallery_rule(
            {
                "wanted_tags": ["artist:alpha"],
                "wanted_tags_exclusive_scope": True,
                "exclusive_scope_name": "artist",
            }
        )
        self.assertEqual({s["id"] for s in res_excl["sample"]}, {self.g1.pk, self.g3.pk, self.g4.pk})

        # accept_if_none_scope="language" with language:english accepts g1, g2 (have language:english)
        # AND g3 (has NO language tag), while rejecting g4 (has language:japanese)
        res_none = preview_wanted_gallery_rule(
            {
                "wanted_tags": ["artist:alpha", "language:english"],
                "wanted_tags_accept_if_none_scope": "language",
            }
        )
        self.assertEqual({s["id"] for s in res_none["sample"]}, {self.g1.pk, self.g2.pk, self.g3.pk})

        # Unknown wanted tag warns and matches 0
        res_missing = preview_wanted_gallery_rule({"wanted_tags": ["artist:does_not_exist"]})
        self.assertTrue(res_missing["valid"])
        self.assertEqual(res_missing["count"], 0)
        self.assertTrue(any("not found" in w for w in res_missing["warnings"]))

    def test_providers_categories_pages_and_wait_for_time(self) -> None:
        res = preview_wanted_gallery_rule(
            {
                "wanted_providers": [str(self.prov_panda.pk)],
                "categories": [str(self.cat_doujin.pk)],
                "wanted_page_count_lower": 30,
                "wanted_page_count_upper": 50,
            }
        )
        self.assertEqual({s["id"] for s in res["sample"]}, {self.g1.pk, self.g4.pk})

        # Exclude provider
        res_excl_prov = preview_wanted_gallery_rule({"unwanted_providers": ["panda"]})
        self.assertEqual({s["id"] for s in res_excl_prov["sample"]}, {self.g3.pk})

        # wait_for_time = 1 day excludes g2 (posted 2 hours ago)
        res_wait = preview_wanted_gallery_rule({"wait_for_time": "1 00:00:00"})
        self.assertEqual({s["id"] for s in res_wait["sample"]}, {self.g1.pk, self.g3.pk, self.g4.pk})

        # Invalid bounds & duration
        bad_bounds = preview_wanted_gallery_rule({"wanted_page_count_lower": 50, "wanted_page_count_upper": 10})
        self.assertFalse(bad_bounds["valid"])
        bad_dur = preview_wanted_gallery_rule({"wait_for_time": "not-a-duration"})
        self.assertFalse(bad_dur["valid"])

    def test_existing_wanted_gallery_reports_already_found_and_no_writes(self) -> None:
        wg = WantedGallery.objects.create(title="Alpha Watch", search_title="Alpha")
        FoundGallery.objects.create(wanted_gallery=wg, gallery=self.g1)

        wg_count_before = WantedGallery.objects.count()
        fg_count_before = FoundGallery.objects.count()
        gm_count_before = GalleryMatch.objects.count()

        res = preview_wanted_gallery_rule({"search_title": "Alpha"}, wanted_gallery_id=wg.pk)
        self.assertTrue(res["valid"])
        self.assertEqual(res["count"], 4)
        self.assertEqual(res["already_found_count"], 1)
        self.assertEqual(res["new_count"], 3)
        by_id = {s["id"]: s for s in res["sample"]}
        self.assertTrue(by_id[self.g1.pk]["already_found"])
        self.assertFalse(by_id[self.g2.pk]["already_found"])

        # Dry run must never create or modify rows
        self.assertEqual(WantedGallery.objects.count(), wg_count_before)
        self.assertEqual(FoundGallery.objects.count(), fg_count_before)
        self.assertEqual(GalleryMatch.objects.count(), gm_count_before)

    def test_empty_rule_warning_and_form_encoded_post(self) -> None:
        self.client.force_login(self.staff)
        resp = self.client.post(self.url, data={})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["valid"])
        self.assertEqual(data["count"], 4)
        self.assertTrue(any("No matching criteria" in w for w in data["warnings"]))

        # Form-encoded multi-value POST works too
        resp2 = self.client.post(
            self.url,
            data={
                "wanted_tags": [str(self.tag_artist_a.pk), str(self.tag_lang_en.pk)],
                "unwanted_tags": [str(self.tag_bad.pk)],
            },
        )
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.json()["count"], 2)

    @override_settings(ES_ENABLED=False, ES_MATCH_ENABLED=False, ES_CLIENT=None)
    def test_match_expression_warns_when_es_disabled(self) -> None:
        res = preview_wanted_gallery_rule(
            {"search_title": "Alpha", "match_expression": 'tags.full:"artist:alpha"'}
        )
        self.assertTrue(res["valid"])
        self.assertIs(res["es_evaluated"], False)
        self.assertEqual(res["count"], 4)
        self.assertTrue(any("Elasticsearch is not enabled" in w for w in res["warnings"]))

    def test_match_expression_with_mocked_es_gallery_index(self) -> None:
        mock_client = MagicMock()
        mock_client.indices.exists.return_value = True

        fake_hit = SimpleNamespace(meta=SimpleNamespace(id=str(self.g1.pk)))
        fake_response = SimpleNamespace(hits=SimpleNamespace(total=SimpleNamespace(value=1), __iter__=lambda s: iter([fake_hit]), __len__=lambda s: 1))
        # Make fake_response.hits iterable directly
        class _Hits(list):
            total = SimpleNamespace(value=1)

        fake_response = SimpleNamespace(hits=_Hits([fake_hit]))

        with (
            override_settings(
                ES_ENABLED=True,
                ES_MATCH_ENABLED=False,
                ES_CLIENT=mock_client,
                ES_GALLERY_INDEX_NAME="test_galleries",
                ES_ONLY_INDEX_PUBLIC=False,
            ),
            patch("elasticsearch.dsl.Search.execute", return_value=fake_response),
        ):
            res = preview_wanted_gallery_rule(
                {"search_title": "Alpha", "match_expression": 'title:"Summer"'}
            )
            self.assertTrue(res["valid"])
            self.assertIs(res["es_evaluated"], True)
            self.assertEqual(res["count"], 1)
            self.assertEqual([s["id"] for s in res["sample"]], [self.g1.pk])

        # Syntax error in ES query_string returns valid=False cleanly
        bad_req = elasticsearch.BadRequestError("query_shard_exception", meta=MagicMock(), body={})
        with (
            override_settings(
                ES_ENABLED=True,
                ES_MATCH_ENABLED=False,
                ES_CLIENT=mock_client,
                ES_GALLERY_INDEX_NAME="test_galleries",
            ),
            patch("elasticsearch.dsl.Search.execute", side_effect=bad_req),
        ):
            res_err = preview_wanted_gallery_rule({"match_expression": "title:("})
            self.assertFalse(res_err["valid"])
            self.assertIn("Invalid Elasticsearch query_string", res_err["error"])

    def test_match_expression_match_index_fallback_cleans_up(self) -> None:
        mock_client = MagicMock()
        mock_client.indices.exists.return_value = True

        captured_ids: list[str] = []

        def fake_bulk(_client, actions, **_kwargs):
            actions_list = list(actions)
            if actions_list and actions_list[0]["_op_type"] == "index":
                captured_ids.extend(a["_id"] for a in actions_list)
            return (len(actions_list), [])

        class _Hits(list):
            total = SimpleNamespace(value=1)

        def fake_execute(_search_self):
            # Return the first temp id as matched
            return SimpleNamespace(hits=_Hits([SimpleNamespace(meta=SimpleNamespace(id=captured_ids[0]))]))

        with (
            override_settings(
                ES_ENABLED=False,
                ES_MATCH_ENABLED=True,
                ES_CLIENT=mock_client,
                ES_MATCH_INDEX_NAME="test_match",
            ),
            patch("elasticsearch.helpers.bulk", side_effect=fake_bulk) as mock_bulk,
            patch("elasticsearch.dsl.Search.execute", autospec=True, side_effect=fake_execute),
        ):
            res = preview_wanted_gallery_rule(
                {"search_title": "Summer", "match_expression": 'title:"Summer"'}
            )
            self.assertTrue(res["valid"])
            self.assertIs(res["es_evaluated"], True)
            self.assertEqual(res["count"], 1)
            self.assertEqual([s["id"] for s in res["sample"]], [self.g1.pk])
            # Bulk called twice: once for index, once for cleanup delete
            self.assertEqual(mock_bulk.call_count, 2)
            delete_actions = mock_bulk.call_args_list[1].args[1]
            self.assertTrue(all(a["_op_type"] == "delete" for a in delete_actions))
            self.assertEqual([a["_id"] for a in delete_actions], captured_ids)

    def test_wanted_templates_render_preview_controls(self) -> None:
        wg = WantedGallery.objects.create(title="Template Test WG", public=True)
        self.client.force_login(self.staff)

        for url in [
            reverse("viewer:wanted-galleries"),
            reverse("viewer:wanted-gallery", args=[wg.pk]),
        ]:
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "wg-preview-btn")
            self.assertContains(resp, self.url)

        self.client.force_login(self.collab_add)
        resp = self.client.get(reverse("viewer:col-create-wanted-gallery"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "wg-preview-btn")
        self.assertContains(resp, self.url)


class GlobalBanFiltersDryRunPreviewTests(TestCase):
    superuser: User
    staff: User
    collab: User
    tag_cn: Tag
    tag_guro: Tag
    tag_ok: Tag
    g1: Gallery
    g2: Gallery
    g3: Gallery
    g4: Gallery
    g_deleted: Gallery
    api_url: str
    save_url: str
    page_url: str

    @classmethod
    def setUpTestData(cls) -> None:
        cls.superuser = cast(User, UserFactory(username="su_ban", is_staff=True, is_superuser=True))
        cls.staff = cast(User, UserFactory(username="staff_ban", is_staff=True, is_superuser=False))
        cls.collab = cast(User, UserFactory(username="collab_ban", is_staff=False))

        cls.tag_cn = cast(Tag, TagFactory(scope="language", name="chinese"))
        cls.tag_guro = cast(Tag, TagFactory(scope="female", name="guro"))
        cls.tag_ok = cast(Tag, TagFactory(scope="language", name="english"))

        cls.g1 = cast(
            Gallery,
            GalleryFactory(
                gid="2001",
                title="Chinese Gallery",
                provider="panda",
                uploader="spammer_1",
            ),
        )
        cls.g1.tags.add(cls.tag_cn)
        ArchiveFactory(gallery=cls.g1, title="Archived Chinese")

        cls.g2 = cast(
            Gallery,
            GalleryFactory(
                gid="2002",
                title="Guro Gallery",
                provider="panda",
                uploader="good_user",
            ),
        )
        cls.g2.tags.add(cls.tag_guro)

        cls.g3 = cast(
            Gallery,
            GalleryFactory(
                gid="2003",
                title="Spammer Upload Only",
                provider="fakku",
                uploader="spammer_1",
            ),
        )
        cls.g3.tags.add(cls.tag_ok)

        cls.g4 = cast(
            Gallery,
            GalleryFactory(
                gid="2004",
                title="Completely Clean Gallery",
                provider="panda",
                uploader="good_user",
            ),
        )
        cls.g4.tags.add(cls.tag_ok)

        cls.g_deleted = cast(
            Gallery,
            GalleryFactory(
                gid="2005",
                title="Deleted Banned Gallery",
                provider="panda",
                uploader="spammer_1",
                status=Gallery.StatusChoices.DELETED,
            ),
        )
        cls.g_deleted.tags.add(cls.tag_cn)

        cls.api_url = reverse("viewer:api-ban-filters-preview")
        cls.save_url = reverse("viewer:api-ban-filters-save")
        cls.page_url = reverse("viewer:ban-filters")

    def setUp(self) -> None:
        clear_cache()
        self.addCleanup(clear_cache)

    def test_permissions_and_methods(self) -> None:
        resp = self.client.post(self.api_url, data=json.dumps({}), content_type="application/json")
        self.assertEqual(resp.status_code, 403)

        self.client.force_login(self.collab)
        resp = self.client.post(self.api_url, data=json.dumps({}), content_type="application/json")
        self.assertEqual(resp.status_code, 403)

        page_resp = self.client.get(self.page_url)
        self.assertEqual(page_resp.status_code, 302)

        self.client.force_login(self.staff)
        resp = self.client.get(self.api_url)
        self.assertEqual(resp.status_code, 405)

        resp = self.client.post(self.api_url, data=json.dumps({"banned_tags": ["language:chinese"]}), content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["valid"])

        page_resp = self.client.get(self.page_url)
        self.assertEqual(page_resp.status_code, 200)
        self.assertContains(page_resp, "Global Ban Filters")
        # Staff without the ban rule permissions can try changes but not save them.
        self.assertNotContains(page_resp, 'id="bf-save-btn"')
        self.assertRedirects(self.client.get(reverse("viewer:ban-filters-preview")), self.page_url)

    def test_combined_tags_and_uploaders_deduplication_and_reasons(self) -> None:
        res = preview_ban_filters(
            banned_tags=["language:chinese", "female:guro", "language:nonexistent"],
            banned_uploaders=["spammer_1", "nobody_here"],
            compare_with_active=False,
        )
        self.assertTrue(res["valid"])
        # g1 matches BOTH tag_cn and spammer_1, g2 matches tag_guro, g3 matches spammer_1 -> 3 unique
        self.assertEqual(res["count"], 3)
        self.assertEqual(res["total_eligible"], 4)
        self.assertEqual(res["with_archives_count"], 1)
        self.assertEqual(res["by_type"]["tags"], 2)
        self.assertEqual(res["by_type"]["uploaders"], 2)

        # Breakdown flags missing tag
        tag_bd = {row["value"]: row for row in res["breakdown"]["banned_tags"]}
        self.assertEqual(tag_bd["language:chinese"]["count"], 1)
        self.assertTrue(tag_bd["language:chinese"]["exists"])
        self.assertEqual(tag_bd["language:nonexistent"]["count"], 0)
        self.assertFalse(tag_bd["language:nonexistent"]["exists"])
        self.assertTrue(any("do not currently exist" in w for w in res["warnings"]))

        # Sample reasons include BOTH reasons for g1
        samples = {s["id"]: s for s in res["sample"]}
        self.assertEqual(set(samples.keys()), {self.g1.pk, self.g2.pk, self.g3.pk})
        self.assertIn("Banned tags: language:chinese", samples[self.g1.pk]["reasons"])
        self.assertIn("Banned uploader: spammer_1", samples[self.g1.pk]["reasons"])
        self.assertEqual(samples[self.g1.pk]["archive_count"], 1)
        self.assertEqual(samples[self.g2.pk]["reasons"], ["Banned tags: female:guro"])
        self.assertEqual(samples[self.g3.pk]["reasons"], ["Banned uploader: spammer_1"])

    def test_ignore_global_filters_warning(self) -> None:
        res = preview_ban_filters(banned_uploaders=["spammer_1"], ignore_global_filters=True, compare_with_active=False)
        self.assertTrue(res["valid"])
        self.assertEqual(res["count"], 2)  # g1, g3
        self.assertTrue(res["ignore_global_filters"])
        self.assertTrue(any("ignore_global_filters" in w for w in res["warnings"]))

    def test_diff_against_saved_rules(self) -> None:
        BanRule.objects.create(kind=BanRule.Kind.TAG, value="language:chinese")

        res = preview_ban_filters(
            banned_tags=["language:chinese", "female:guro"],
            banned_uploaders=["spammer_1"],
            compare_with_active=True,
        )
        self.assertTrue(res["valid"])
        diff = res["diff"]
        self.assertTrue(diff["has_changes"])
        self.assertEqual(diff["added_tags"], ["female:guro"])
        self.assertEqual(diff["removed_tags"], [])
        self.assertEqual(diff["added_uploaders"], ["spammer_1"])
        # g1 was already matched by language:chinese; g2 & g3 are newly matched!
        self.assertEqual(diff["newly_matched_count"], 2)

    def test_save_api_replaces_rules(self) -> None:
        BanRule.objects.create(kind=BanRule.Kind.TAG, value="language:chinese", notes="keep me")
        BanRule.objects.create(kind=BanRule.Kind.UPLOADER, value="old_spammer")
        payload = {
            "banned_tags": ["language:chinese", " female:guro ", "female:guro", ""],
            "banned_uploaders": [],
            "banned_search_queries": ['title:"Clean"'],
        }

        self.client.force_login(self.staff)
        resp = self.client.post(self.save_url, data=json.dumps(payload), content_type="application/json")
        self.assertEqual(resp.status_code, 403)
        self.staff.user_permissions.add(
            *Permission.objects.filter(content_type__app_label="viewer", codename__in=["add_banrule", "delete_banrule"])
        )
        self.staff = User.objects.get(pk=self.staff.pk)
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(self.page_url), 'id="bf-save-btn"')

        active_ban_rules()  # cached before the save: the save must clear it
        resp = self.client.post(self.save_url, data=json.dumps(payload), content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["added"], {"tag": ["female:guro"], "search_query": ['title:"Clean"']})
        self.assertEqual(data["removed"], {"uploader": ["old_spammer"]})
        self.assertEqual(
            set(BanRule.objects.values_list("kind", "value")),
            {("tag", "language:chinese"), ("tag", "female:guro"), ("search_query", 'title:"Clean"')},
        )
        self.assertEqual(BanRule.objects.get(value="language:chinese").notes, "keep me")
        self.assertEqual(BanRule.objects.get(value="female:guro").user, self.staff)
        rules = active_ban_rules()
        self.assertEqual(rules.tags, frozenset({"language:chinese", "female:guro"}))
        self.assertEqual(rules.uploaders, frozenset())

        bad = self.client.post(self.save_url, data=json.dumps({"banned_tags": "x"}), content_type="application/json")
        self.assertEqual(bad.status_code, 400)

    def test_crawl_discard_uses_saved_rules(self) -> None:
        from core.base.setup import Settings
        from core.base.setup_utilities import GeneralUtils

        utils = GeneralUtils(Settings(load_from_config={}))
        self.assertEqual(utils.discard_by_gallery_data(["language:chinese"], uploader="spammer_1"), (False, []))

        replace_ban_rules(tags=["language:chinese"], uploaders=["spammer_1"], search_queries=[])
        discarded, reasons = utils.discard_by_gallery_data(["language:chinese", "other"], uploader="spammer_1")
        self.assertTrue(discarded)
        self.assertEqual(reasons, ["Banned tags: language:chinese", "Banned uploader: spammer_1"])

    @override_settings(ES_ENABLED=False, ES_MATCH_ENABLED=False, ES_CLIENT=None)
    def test_banned_search_queries_when_es_disabled(self) -> None:
        res = preview_ban_filters(
            banned_search_queries=['title:"Clean"'],
            compare_with_active=False,
        )
        self.assertTrue(res["valid"])
        self.assertIs(res["es_evaluated"], False)
        self.assertEqual(res["count"], 0)
        q_row = res["breakdown"]["banned_search_queries"][0]
        self.assertFalse(q_row["evaluated"])
        self.assertIsNone(q_row["count"])
        self.assertTrue(any("Elasticsearch is not enabled" in w for w in res["warnings"]))

    def test_banned_search_queries_with_mocked_es_gallery_index(self) -> None:
        mock_client = MagicMock()
        mock_client.indices.exists.return_value = True

        class _Hits(list):
            total = SimpleNamespace(value=1)

        fake_response = SimpleNamespace(hits=_Hits([SimpleNamespace(meta=SimpleNamespace(id=str(self.g4.pk)))]))

        with (
            override_settings(
                ES_ENABLED=True,
                ES_MATCH_ENABLED=False,
                ES_CLIENT=mock_client,
                ES_GALLERY_INDEX_NAME="test_galleries",
                ES_ONLY_INDEX_PUBLIC=False,
            ),
            patch("elasticsearch.dsl.Search.execute", return_value=fake_response),
        ):
            res = preview_ban_filters(
                banned_tags=["language:chinese"],
                banned_search_queries=['title:"Clean"'],
                compare_with_active=False,
            )
            self.assertTrue(res["valid"])
            self.assertIs(res["es_evaluated"], True)
            self.assertEqual(res["count"], 2)  # g1 + g4
            self.assertEqual(res["by_type"]["search_queries"], 1)
            samples = {s["id"]: s for s in res["sample"]}
            self.assertIn('Banned search query: title:"Clean"', samples[self.g4.pk]["reasons"])

    def test_tools_page_links_the_ban_filters(self) -> None:
        self.client.force_login(self.staff)
        tools_resp = self.client.get(reverse("viewer:tools"))
        self.assertEqual(tools_resp.status_code, 200)
        self.assertContains(tools_resp, self.page_url)
        self.assertContains(tools_resp, reverse("viewer:backlog-sources"))

        self.client.force_login(self.superuser)
        settings_resp = self.client.get(reverse("viewer:tools-id", args=["modify_settings_editor"]))
        self.assertEqual(settings_resp.status_code, 200)
        self.assertNotContains(settings_resp, "banFiltersPreviewModal")
