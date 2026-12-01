"""Tests for reworked Archive Groups UI, dynamic groups, Smart View linking, API, and static-only guards."""

import json

from django.contrib.auth.models import Permission, User
from django.test import Client, TestCase
from django.urls import reverse

from viewer.models import (
    Archive,
    ArchiveGroup,
    ArchiveGroupEntry,
    Gallery,
    SavedFilterPreset,
    Tag,
    WantedGallery,
)
from viewer.services import archive_groups as ag_service
from viewer.services import release_series_group as rsg
from viewer.services.archive_selection import filter_archives as selection_filter_archives
from viewer.services.release_series import ConfigError
from viewer.signals import wanted_gallery_found


def _make_user(username: str, *perms: str, staff: bool = False) -> User:
    user = User.objects.create_user(username=username, password="password123", is_staff=staff)
    if perms:
        user.user_permissions.add(*Permission.objects.filter(codename__in=perms))
    return user


class ArchiveGroupDynamicAndUiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = _make_user("ag_staff", staff=True)
        cls.editor = _make_user(
            "ag_editor",
            "add_archivegroup",
            "change_archivegroup",
            "delete_archivegroup",
            "change_archivegroupentry",
            "delete_archivegroupentry",
            "expand_archive",
            "manage_archive",
        )
        cls.basic_user = _make_user("ag_viewer")

        cls.tag_en = Tag.objects.create(scope="language", name="english")
        cls.tag_jp = Tag.objects.create(scope="language", name="japanese")

        cls.gal_en_pub = Gallery.objects.create(
            gid="g-en-1", provider="panda", title="English Gal", category="Doujinshi", public=True
        )
        cls.gal_jp_pub = Gallery.objects.create(
            gid="g-jp-1", provider="panda", title="Japanese Gal", category="Manga", public=True
        )

        cls.arch_en_pub = Archive.objects.create(
            title="Alpha Translated",
            zipped="alpha.zip",
            crc32="11111111",
            filecount=24,
            filesize=2048,
            public=True,
            extracted=True,
            gallery=cls.gal_en_pub,
            user=cls.staff,
        )
        cls.arch_en_pub.tags.add(cls.tag_en)

        cls.arch_en_priv = Archive.objects.create(
            title="Beta Translated Private",
            zipped="beta.zip",
            crc32="22222222",
            filecount=36,
            filesize=4096,
            public=False,
            extracted=False,
            gallery=cls.gal_en_pub,
            user=cls.staff,
        )
        cls.arch_en_priv.tags.add(cls.tag_en)

        cls.arch_jp_pub = Archive.objects.create(
            title="Gamma Japanese",
            zipped="gamma.zip",
            crc32="33333333",
            filecount=18,
            filesize=1024,
            public=True,
            extracted=False,
            gallery=cls.gal_jp_pub,
            user=cls.staff,
        )
        cls.arch_jp_pub.tags.add(cls.tag_jp)

        cls.preset_en = SavedFilterPreset.objects.create(
            name="English Releases",
            slug="english-releases",
            target=SavedFilterPreset.Target.ARCHIVE,
            filter_params={"tags": "language:english", "sort": "title", "asc_desc": "asc"},
            owner=cls.staff,
            is_shared=True,
            is_public=True,
        )
        cls.preset_private = SavedFilterPreset.objects.create(
            name="Private Triage",
            slug="private-triage",
            target=SavedFilterPreset.Target.ARCHIVE,
            filter_params={"non_public": "1"},
            owner=cls.staff,
            is_shared=True,
            is_public=False,
        )

    def test_clean_dynamic_filter_enforces_public_safety_and_cycle_prevention(self):
        static_group = ArchiveGroup.objects.create(title="Static Base", group_type=ArchiveGroup.GroupType.STATIC)
        dyn_group = ArchiveGroup.objects.create(
            title="Dynamic Base",
            group_type=ArchiveGroup.GroupType.DYNAMIC,
            filter_params={"tags": "language:english"},
        )

        # Referencing a static group is allowed (for non-public dynamic group).
        cleaned = ag_service.clean_dynamic_filter(
            {"archive_group": str(static_group.pk), "only_favorites": "1"},
            self.staff,
            public=False,
        )
        self.assertEqual(cleaned, {"archive_group": str(static_group.pk)})
        self.assertNotIn("only_favorites", cleaned)

        # Referencing a dynamic group is rejected (cycle prevention).
        with self.assertRaises(ValueError):
            ag_service.clean_dynamic_filter({"archive_group": str(dyn_group.pk)}, self.staff, public=False)

        # Referencing self is rejected.
        with self.assertRaises(ValueError):
            ag_service.clean_dynamic_filter(
                {"archive_group": str(static_group.pk)}, self.staff, public=False, exclude_group_pk=static_group.pk
            )

        # Public dynamic groups reject non-public-safe filter keys.
        with self.assertRaises(ValueError):
            ag_service.clean_dynamic_filter({"non_public": "1"}, self.staff, public=True)

        # Public-safe filter succeeds with public=True.
        ok = ag_service.clean_dynamic_filter({"tags": "language:english"}, self.staff, public=True)
        self.assertEqual(ok, {"tags": "language:english"})

    def test_dynamic_group_live_preset_evaluation_and_anonymous_public_safety(self):
        dyn = ArchiveGroup.objects.create(
            title="English Dynamic",
            group_type=ArchiveGroup.GroupType.DYNAMIC,
            filter_preset=self.preset_en,
            filter_params=self.preset_en.filter_params,
            public=True,
        )

        # Authenticated resolves both public and private English archives.
        auth_ids = list(ag_service.resolve_group_archives(dyn, authenticated=True, user=self.staff).values_list("pk", flat=True))
        self.assertEqual(auth_ids, [self.arch_en_pub.pk, self.arch_en_priv.pk])

        # Anonymous resolves ONLY public English archive.
        anon_ids = list(ag_service.resolve_group_archives(dyn, authenticated=False).values_list("pk", flat=True))
        self.assertEqual(anon_ids, [self.arch_en_pub.pk])

        # archive_selection filter_archives(archive_group=<dynamic_id>) works too.
        selected_ids = set(selection_filter_archives({"archive_group": str(dyn.pk)}).values_list("pk", flat=True))
        self.assertEqual(selected_ids, {self.arch_en_pub.pk, self.arch_en_priv.pk})

    def test_explorer_detail_edit_and_convert_to_static_flow(self):
        client = Client()
        client.force_login(self.editor)

        # 1. Create a dynamic group linked to the Smart View via explorer POST.
        resp = client.post(
            reverse("viewer:archive-groups"),
            {
                "submit-archive-group": "Submit",
                "title": "Smart English Group",
                "details": "Auto-updated from Smart View",
                "position": "3",
                "public": "on",
                "group_type": ArchiveGroup.GroupType.DYNAMIC,
                "filter_preset": str(self.preset_en.pk),
            },
        )
        self.assertEqual(resp.status_code, 302)
        group = ArchiveGroup.objects.get(title="Smart English Group")
        self.assertTrue(group.is_dynamic)
        self.assertEqual(group.filter_preset_id, self.preset_en.pk)

        # 2. Explorer renders with dynamic badge & Smart View badge.
        explorer_resp = client.get(reverse("viewer:archive-groups"), {"group_type": "dynamic"})
        self.assertEqual(explorer_resp.status_code, 200)
        self.assertContains(explorer_resp, "Smart English Group")
        self.assertContains(explorer_resp, "English Releases")

        # 3. Detail view renders both grid and list modes.
        detail_url = reverse("viewer:archive-group", args=[group.title_slug])
        detail_resp = client.get(detail_url)
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "Alpha Translated")
        self.assertContains(detail_resp, "Beta Translated Private")
        self.assertNotContains(detail_resp, "Gamma Japanese")

        list_resp = client.get(detail_url, {"view": "list"})
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, "Alpha Translated")

        # 4. Main search ?archive-group=<slug> resolves dynamic group!
        search_resp = client.get(reverse("viewer:archive-search"), {"archive-group": group.title_slug, "group-order": "1"})
        self.assertEqual(search_resp.status_code, 200)
        self.assertContains(search_resp, "Alpha Translated")
        self.assertNotContains(search_resp, "Gamma Japanese")

        # 5. GET ?convert_to_static is rejected with 405; POST converts dynamic to static.
        self.assertEqual(client.get(detail_url + "?convert_to_static=1").status_code, 405)
        convert_resp = client.post(detail_url, {"convert_to_static": "1"})
        self.assertEqual(convert_resp.status_code, 302)
        group.refresh_from_db()
        self.assertTrue(group.is_static)
        self.assertIsNone(group.filter_preset_id)
        self.assertEqual(group.filter_params, {})
        self.assertEqual(
            list(group.archivegroupentry_set.order_by("position").values_list("archive_id", flat=True)),
            [self.arch_en_pub.pk, self.arch_en_priv.pk],
        )

    def test_static_only_guards_across_api_wanted_and_release_series(self):
        dyn = ArchiveGroup.objects.create(
            title="Guarded Dynamic",
            group_type=ArchiveGroup.GroupType.DYNAMIC,
            filter_params={"tags": "language:english"},
            public=True,
        )
        client = Client()
        client.force_login(self.editor)

        # API: POST /api/v1/?archive-group-entry=<dyn.pk> is rejected with 400.
        resp = client.post(
            f"/api/v1/?archive-group-entry={dyn.pk}",
            data=json.dumps({"archive": {"id": self.arch_jp_pub.pk}, "title": "Nope"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)

        # API: batch-add on dynamic group is rejected with 400.
        resp = client.post(
            reverse("viewer:api-archive-group-batch-add", args=[dyn.pk]),
            data=json.dumps({"archive_ids": [self.arch_jp_pub.pk]}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)

        # Release series: update_group rejects dynamic groups.
        with self.assertRaises(ConfigError):
            rsg.update_group(dyn, [], set(), rsg.GroupMode.ADD)

        # WantedGallery signal handler skips dynamic group cleanly without creating entries.
        wanted = WantedGallery.objects.create(title="Wanted Dyn", add_to_archive_group=dyn)
        wanted_gallery_found.send(
            sender=Gallery,
            gallery=self.gal_jp_pub,
            archive=self.arch_jp_pub,
            wanted_gallery_list=[wanted],
        )
        self.assertEqual(ArchiveGroupEntry.objects.filter(archive_group=dyn).count(), 0)

    def test_editor_json_endpoints_preview_batch_add_and_convert(self):
        static_group = ArchiveGroup.objects.create(title="Editor Static", group_type=ArchiveGroup.GroupType.STATIC)
        dyn_group = ArchiveGroup.objects.create(
            title="Editor Dynamic",
            group_type=ArchiveGroup.GroupType.DYNAMIC,
            filter_params={"tags": "language:english"},
            public=True,
        )

        client = Client()
        client.force_login(self.editor)

        # 1. Bootstrap list API.
        list_resp = client.get(reverse("viewer:api-archive-groups"))
        self.assertEqual(list_resp.status_code, 200)
        list_data = list_resp.json()
        self.assertGreaterEqual(len(list_data["groups"]), 2)
        self.assertTrue(any(p["slug"] == "english-releases" for p in list_data["presets"]))

        # 2. Preview filter API (valid + invalid public-safety case).
        preview_ok = client.post(
            reverse("viewer:api-archive-groups-preview-filter"),
            data=json.dumps({"filter_params": {"tags": "language:english"}, "public": True}),
            content_type="application/json",
        ).json()
        self.assertTrue(preview_ok["valid"])
        self.assertEqual(preview_ok["count"], 1)  # only public English archive when public=True

        preview_bad = client.post(
            reverse("viewer:api-archive-groups-preview-filter"),
            data=json.dumps({"filter_params": {"non_public": "1"}, "public": True}),
            content_type="application/json",
        ).json()
        self.assertFalse(preview_bad["valid"])
        self.assertIn("non_public", preview_bad["error"])

        # 3. Batch add archives to static group.
        batch_resp = client.post(
            reverse("viewer:api-archive-group-batch-add", args=[static_group.pk]),
            data=json.dumps({"archive_ids": [self.arch_en_pub.pk, self.arch_jp_pub.pk, self.arch_en_pub.pk]}),
            content_type="application/json",
        )
        self.assertEqual(batch_resp.status_code, 200)
        batch_data = batch_resp.json()
        self.assertEqual(batch_data["added"], 2)
        self.assertEqual(len(batch_data["group"]["archive_group_entries"]), 2)

        # 4. GET /api/v1/?archive-group=<dyn.pk> returns dynamic metadata + resolved entries.
        api_get = client.get(f"/api/v1/?archive-group={dyn_group.pk}")
        self.assertEqual(api_get.status_code, 200)
        api_data = api_get.json()
        self.assertEqual(api_data["group_type"], "dynamic")
        self.assertEqual(api_data["total_count"], 2)
        self.assertEqual(len(api_data["archive_group_entries"]), 2)

        # 5. Convert dynamic group via JSON API.
        conv_resp = client.post(
            reverse("viewer:api-archive-group-convert-to-static", args=[dyn_group.pk]),
            data="{}",
            content_type="application/json",
        )
        self.assertEqual(conv_resp.status_code, 200)
        conv_data = conv_resp.json()
        self.assertEqual(conv_data["entries_created"], 2)
        self.assertEqual(conv_data["group"]["group_type"], "static")

    def test_display_options_validation_extended_view_and_overrides(self):
        # 1. clean_display_options validation
        self.assertEqual(
            ag_service.clean_display_options({"view": "extended", "per_page": "96", "show_thumbnails": False}),
            {"view": "extended", "per_page": 96, "show_thumbnails": False},
        )
        with self.assertRaises(ValueError):
            ag_service.clean_display_options({"view": "invalid"})
        with self.assertRaises(ValueError):
            ag_service.clean_display_options({"per_page": 50})

        # 2. Group configured with Extended default view + hidden covers + 24/page
        checking_group = ArchiveGroup.objects.create(
            title="Tag Audit Group",
            group_type=ArchiveGroup.GroupType.DYNAMIC,
            filter_params={"tags": "language:english"},
            display_options={"view": "extended", "per_page": 24, "show_thumbnails": False},
            public=True,
        )

        client = Client()
        client.force_login(self.editor)
        detail_url = reverse("viewer:archive-group", args=[checking_group.title_slug])

        # Default load uses Extended view (shows scoped tags & Covers: Off) without needing ?view=extended
        resp_default = client.get(detail_url)
        self.assertEqual(resp_default.status_code, 200)
        self.assertEqual(resp_default.context["view_mode"], "extended")
        self.assertEqual(resp_default.context["per_page"], 24)
        self.assertFalse(resp_default.context["show_thumbnails"])
        self.assertContains(resp_default, "Archive &amp; Tags")
        self.assertContains(resp_default, "english")
        self.assertContains(resp_default, "Covers: Off")

        # Manual query-param overrides still work cleanly
        resp_override = client.get(detail_url, {"view": "grid", "limit": "96"})
        self.assertEqual(resp_override.status_code, 200)
        self.assertEqual(resp_override.context["view_mode"], "grid")
        self.assertEqual(resp_override.context["per_page"], 96)

        resp_thumbs = client.get(detail_url, {"view": "extended", "thumbs": "1"})
        self.assertEqual(resp_thumbs.status_code, 200)
        self.assertTrue(resp_thumbs.context["show_thumbnails"])
        self.assertContains(resp_thumbs, "Covers: On")

        # 3. API PUT updates display_options and rejects invalid values
        bad_put = client.put(
            f"/api/v1/?archive-group={checking_group.pk}",
            data=json.dumps({"title": "Tag Audit Group", "display_options": {"view": "bogus"}}),
            content_type="application/json",
        )
        self.assertEqual(bad_put.status_code, 400)

        good_put = client.put(
            f"/api/v1/?archive-group={checking_group.pk}",
            data=json.dumps(
                {
                    "title": "Tag Audit Group",
                    "display_options": {"view": "list", "per_page": 48, "show_thumbnails": True},
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(good_put.status_code, 200)
        self.assertEqual(
            good_put.json()["display_options"],
            {"view": "list", "per_page": 48, "show_thumbnails": True},
        )

        # 4. Django edit form updates display_options cleanly
        edit_url = reverse("viewer:archive-group-edit", args=[checking_group.title_slug])
        edit_resp = client.post(
            edit_url,
            {
                "submit-archive-group": "Submit",
                "title": "Tag Audit Group",
                "details": "",
                "position": "1",
                "public": "on",
                "group_type": ArchiveGroup.GroupType.DYNAMIC,
                "df_tags": "language:english",
                "default_view": "extended",
                "default_per_page": "96",
                # show_thumbnails omitted => False
            },
        )
        self.assertEqual(edit_resp.status_code, 302)
        checking_group.refresh_from_db()
        self.assertEqual(
            checking_group.display_options,
            {"view": "extended", "per_page": 96, "show_thumbnails": False},
        )
