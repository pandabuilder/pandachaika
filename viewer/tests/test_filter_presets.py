import datetime
import io
import json
from unittest.mock import MagicMock, patch

from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from viewer.models import (
    Archive,
    ArchiveFileCheck,
    Gallery,
    SavedFilterPreset,
    UserArchivePrefs,
    WantedGallery,
)
from viewer.services.admin_report import ReportOptions, build_admin_report
from viewer.services.archive_selection import (
    clean_filter,
    filter_archives,
    is_filter_public_safe,
)
from viewer.services.filter_presets import (
    can_use_preset,
    validate_and_save_preset,
    visible_presets,
)
from viewer.tests.factories import ArchiveFactory, GalleryFactory
from viewer.tests.support import make_user


class ArchiveSelectionUpgradeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.staff = make_user("staff", staff=True)
        cls.manager = make_user("manager", "manage_archive")
        cls.recycler = make_user("recycler", "manage_archive", "recycle_archive")
        cls.marker = make_user("marker", "manage_archive", "view_marks")

    def test_relative_date_filters_and_validation(self):
        now = timezone.now()
        recent_gallery = GalleryFactory.create(posted=now - datetime.timedelta(days=2), rating="4.5")
        old_gallery = GalleryFactory.create(posted=now - datetime.timedelta(days=40), rating="2.0")
        recent = ArchiveFactory.create(gallery=recent_gallery, title="Recent")
        old = ArchiveFactory.create(gallery=old_gallery, title="Old")
        Archive.objects.filter(pk=recent.pk).update(create_date=now - datetime.timedelta(days=2))
        Archive.objects.filter(pk=old.pk).update(create_date=now - datetime.timedelta(days=40))

        self.assertEqual(
            set(filter_archives({"created_within_days": "7"}).values_list("pk", flat=True)),
            {recent.pk},
        )
        self.assertEqual(
            set(filter_archives({"created_older_than_days": "10"}).values_list("pk", flat=True)),
            {old.pk},
        )
        self.assertEqual(
            set(filter_archives({"posted_within_days": "7"}).values_list("pk", flat=True)),
            {recent.pk},
        )
        self.assertEqual(
            set(filter_archives({"posted_older_than_days": "10"}).values_list("pk", flat=True)),
            {old.pk},
        )
        self.assertEqual(
            set(filter_archives({"rating_from": "4"}).values_list("pk", flat=True)),
            {recent.pk},
        )

        with self.assertRaises(ValueError):
            clean_filter({"created_within_days": "0"}, self.staff)
        with self.assertRaises(ValueError):
            clean_filter({"created_older_than_days": "-5"}, self.staff)
        with self.assertRaises(ValueError):
            clean_filter({"gallery__status": "999"}, self.staff)

        self.assertEqual(
            clean_filter(
                {
                    "created_within_days": "7",
                    "rating_from": "4",
                    "gallery__status": str(Gallery.StatusChoices.DELETED),
                    "only_favorites": "1",
                    "sort_by": json.dumps([{"id": "create_date", "desc": True}, {"id": "evil", "desc": False}]),
                },
                self.staff,
            ),
            {
                "created_within_days": "7",
                "rating_from": "4",
                "gallery__status": str(Gallery.StatusChoices.DELETED),
                "only_favorites": "1",
                "sort_by": '[{"id":"create_date","desc":true}]',
            },
        )
        # gallery__status "0" (blank choice in form) is dropped cleanly.
        self.assertEqual(clean_filter({"gallery__status": "0"}, self.staff), {})

    def test_granular_permissions_and_public_safety(self):
        self.assertEqual(clean_filter({"recycled": "1", "storage": "cold"}, self.recycler), {"recycled": "1"})
        self.assertEqual(clean_filter({"mark_reason": "dup", "recycled": "1"}, self.marker), {"mark_reason": "dup"})
        self.assertTrue(is_filter_public_safe({"title": "foo", "tags": "artist:bar", "posted_within_days": "7", "sort": "posted"}))
        self.assertFalse(is_filter_public_safe({"recycled": "1"}))
        self.assertFalse(is_filter_public_safe({"non_public": "1"}))
        self.assertFalse(is_filter_public_safe({"only_favorites": "1"}))
        self.assertFalse(is_filter_public_safe({"mark_reason": "dup"}))
        self.assertFalse(is_filter_public_safe({"sort": "create_date"}))


class SavedFilterPresetServiceAndApiTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.staff = make_user("staff", staff=True)
        cls.manager = make_user("manager", "manage_archive")
        cls.other_manager = make_user("other_manager", "manage_archive")
        cls.plain = make_user("plain")

    def setUp(self):
        self.list_url = reverse("viewer:api-filter-presets")

    def test_slug_uniqueness_and_validation(self):
        p1 = validate_and_save_preset(
            user=self.staff,
            target=SavedFilterPreset.Target.ARCHIVE,
            name="Private Check",
            filter_params={"non_public": "1"},
        )
        p2 = validate_and_save_preset(
            user=self.staff,
            target=SavedFilterPreset.Target.ARCHIVE,
            name="Private Check",
            filter_params={"non_public": "1", "extracted": "1"},
        )
        self.assertEqual(p1.slug, "private-check")
        self.assertEqual(p2.slug, "private-check-2")

        with self.assertRaises(ValueError):
            validate_and_save_preset(
                user=self.staff,
                target=SavedFilterPreset.Target.ARCHIVE,
                name="Unsafe Public",
                filter_params={"recycled": "1"},
                is_public=True,
            )

        with self.assertRaises(ValueError):
            validate_and_save_preset(
                user=self.staff,
                target=SavedFilterPreset.Target.ARCHIVE,
                name="Fav Report",
                filter_params={"only_favorites": "1"},
                pin_to_report=True,
            )

        with self.assertRaises(ValueError):
            validate_and_save_preset(
                user=self.staff,
                target=SavedFilterPreset.Target.ARCHIVE,
                name="Empty",
                filter_params={},
            )

    def test_visibility_and_permission_isolation(self):
        personal = validate_and_save_preset(
            user=self.manager,
            target=SavedFilterPreset.Target.ARCHIVE,
            name="My Personal",
            filter_params={"public": "1"},
        )
        shared_safe = validate_and_save_preset(
            user=self.staff,
            target=SavedFilterPreset.Target.ARCHIVE,
            name="Shared Safe",
            filter_params={"public": "1"},
            is_shared=True,
        )
        shared_staff_only = validate_and_save_preset(
            user=self.staff,
            target=SavedFilterPreset.Target.ARCHIVE,
            name="Shared Recycled",
            filter_params={"recycled": "1"},
            is_shared=True,
        )
        public_preset = validate_and_save_preset(
            user=self.staff,
            target=SavedFilterPreset.Target.ARCHIVE,
            name="Public Recent",
            filter_params={"posted_within_days": "30"},
            is_public=True,
        )

        # Other manager sees shared_safe and public_preset, NOT personal or shared_staff_only.
        other_ids = [p.pk for p in visible_presets(self.other_manager, SavedFilterPreset.Target.ARCHIVE)]
        self.assertIn(shared_safe.pk, other_ids)
        self.assertIn(public_preset.pk, other_ids)
        self.assertNotIn(personal.pk, other_ids)
        self.assertNotIn(shared_staff_only.pk, other_ids)

        # Anonymous sees only public_preset when allow_public_for_anonymous=True.
        anon_ids = [
            p.pk
            for p in visible_presets(None, SavedFilterPreset.Target.ARCHIVE, allow_public_for_anonymous=True)
        ]
        self.assertEqual(anon_ids, [public_preset.pk])
        self.assertFalse(can_use_preset(shared_staff_only, self.other_manager))
        self.assertTrue(can_use_preset(shared_staff_only, self.staff))

    def test_crud_api_lifecycle_and_permissions(self):
        # Plain user cannot create archive presets
        self.client.force_login(self.plain)
        res = self.client.post(
            self.list_url,
            data=json.dumps({"target": "archive", "name": "Nope", "filter_params": {"public": "1"}}),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 403)

        # Manager can create personal/shared archive preset, but is_public / pin_to_report are ignored
        self.client.force_login(self.manager)
        res = self.client.post(
            self.list_url,
            data=json.dumps(
                {
                    "target": "archive",
                    "name": "Manager View",
                    "description": "Public ones",
                    "filter_params": {"public": "1", "recycled": "1"},
                    "is_shared": True,
                    "is_public": True,
                    "pin_to_report": True,
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(res.status_code, 201)
        preset_data = res.json()["preset"]
        self.assertEqual(preset_data["filter_params"], {"public": "1"})
        self.assertTrue(preset_data["is_shared"])
        self.assertFalse(preset_data["is_public"])
        self.assertFalse(preset_data["pin_to_report"])
        detail_url = reverse("viewer:api-filter-preset-detail", args=[preset_data["id"]])

        # Other manager can GET (shared), cannot PATCH or DELETE
        self.client.force_login(self.other_manager)
        self.assertEqual(self.client.get(detail_url).status_code, 200)
        self.assertEqual(
            self.client.patch(
                detail_url,
                data=json.dumps({"name": "Hijacked"}),
                content_type="application/json",
            ).status_code,
            403,
        )
        self.assertEqual(self.client.delete(detail_url).status_code, 403)

        # Owner can PATCH and DELETE
        self.client.force_login(self.manager)
        patch_res = self.client.patch(
            detail_url,
            data=json.dumps({"name": "Updated View", "filter_params": {"non_public": "1"}}),
            content_type="application/json",
        )
        self.assertEqual(patch_res.status_code, 200)
        self.assertEqual(patch_res.json()["preset"]["name"], "Updated View")
        self.assertEqual(patch_res.json()["preset"]["filter_params"], {"non_public": "1"})

        del_res = self.client.delete(detail_url)
        self.assertEqual(del_res.status_code, 200)
        self.assertFalse(SavedFilterPreset.objects.filter(pk=preset_data["id"]).exists())


class ArchiveManagerPickerAndFileCheckTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.staff = make_user("staff", "manage_archive", "recycle_archive", "view_marks", staff=True)
        cls.manager = make_user("manager", "manage_archive")
        cls.pub_archive = ArchiveFactory.create(title="Public Item", public=True)
        cls.priv_archive = ArchiveFactory.create(title="Private Item", public=False)
        cls.binned_archive = ArchiveFactory.create(title="Binned Item", public=False, binned=True)

        cls.priv_preset = validate_and_save_preset(
            user=cls.staff,
            target=SavedFilterPreset.Target.ARCHIVE,
            name="Private Items",
            filter_params={"non_public": "1"},
            is_shared=True,
        )
        cls.binned_preset = validate_and_save_preset(
            user=cls.staff,
            target=SavedFilterPreset.Target.ARCHIVE,
            name="Recycled Only",
            filter_params={"recycled": "1"},
            is_shared=True,
        )

    def test_manage_archives_and_archive_manager_json_with_preset(self):
        self.client.force_login(self.manager)
        res = self.client.get(reverse("viewer:manage-archives"), {"preset": self.priv_preset.slug})
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Private Item")
        self.assertNotContains(res, "Public Item")
        self.assertContains(res, "Smart Views")

        # Manager cannot apply staff-only recycled preset
        json_res = self.client.get(reverse("viewer:archive-manager"), {"json": "1", "preset": self.binned_preset.slug})
        data = json.loads(json_res.content)
        self.assertIsNone(data["active_preset"])
        self.assertNotIn(self.binned_archive.pk, [r["id"] for r in data["results"]])
        self.assertEqual([p["slug"] for p in data["presets"]], [self.priv_preset.slug])

        # Staff CAN apply recycled preset via archive_manager?json=1
        self.client.force_login(self.staff)
        staff_res = self.client.get(reverse("viewer:archive-manager"), {"json": "1", "preset": self.binned_preset.slug})
        staff_data = json.loads(staff_res.content)
        self.assertEqual(staff_data["active_preset"]["slug"], self.binned_preset.slug)
        self.assertEqual([r["id"] for r in staff_data["results"]], [self.binned_archive.pk])

    def test_archive_picker_api_preset(self):
        self.client.force_login(self.staff)
        res = self.client.get(reverse("viewer:api-archive-picker"), {"preset": self.priv_preset.slug})
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual([r["id"] for r in data["results"]], [self.priv_archive.pk])
        self.assertEqual(data["active_preset"]["slug"], self.priv_preset.slug)
        self.assertGreaterEqual(len(data["presets"]), 2)

    @patch("workers.client.enqueue")
    def test_file_check_start_and_rerun_with_preset(self, mock_enqueue):
        mock_task = MagicMock(pk=123)
        mock_enqueue.return_value = mock_task

        self.client.force_login(self.staff)
        url = reverse("viewer:archive-file-check")

        # GET with ?preset= prefills preset scope
        get_res = self.client.get(url, {"preset": self.priv_preset.slug})
        self.assertEqual(get_res.status_code, 200)
        self.assertEqual(get_res.context["prefill_preset"].pk, self.priv_preset.pk)

        # Start check with scope=preset
        post_res = self.client.post(url, {"action": "start", "scope": "preset", "preset_id": str(self.priv_preset.pk)})
        self.assertEqual(post_res.status_code, 302)
        check = ArchiveFileCheck.objects.order_by("-pk").first()
        self.assertIsNotNone(check)
        assert check is not None
        self.assertEqual(check.scope, ArchiveFileCheck.Scope.FILTER)
        self.assertEqual(check.filter_preset_id, self.priv_preset.pk)
        self.assertEqual(check.filter_params, {"non_public": "1"})
        self.assertEqual(check.filter_count, 1)
        self.assertIn("Preset 'Private Items'", check.scope_description)

        # Status API includes preset metadata
        status_res = self.client.get(reverse("viewer:api-archive-file-check-status", args=[check.pk]))
        self.assertEqual(status_res.json()["filter_preset_slug"], self.priv_preset.slug)

        # Update preset filter, then rerun -> picks up updated preset filter
        self.priv_preset.filter_params = {"public": "1"}
        self.priv_preset.save()
        rerun_res = self.client.post(url, {"action": "rerun", "check": str(check.pk)})
        self.assertEqual(rerun_res.status_code, 302)
        rerun_check = ArchiveFileCheck.objects.order_by("-pk").first()
        assert rerun_check is not None
        self.assertNotEqual(rerun_check.pk, check.pk)
        self.assertEqual(rerun_check.filter_preset_id, self.priv_preset.pk)
        self.assertEqual(rerun_check.filter_params, {"public": "1"})

        # Delete preset, rerun original check -> falls back to stored snapshot filter_params
        self.priv_preset.delete()
        rerun_res_2 = self.client.post(url, {"action": "rerun", "check": str(check.pk)})
        self.assertEqual(rerun_res_2.status_code, 302)
        fallback_check = ArchiveFileCheck.objects.order_by("-pk").first()
        assert fallback_check is not None
        self.assertIsNone(fallback_check.filter_preset_id)
        self.assertEqual(fallback_check.filter_params, {"non_public": "1"})


class ExtrasIntegrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.staff = make_user("staff", staff=True)
        cls.gallery_manager = make_user("gman", "manage_gallery")
        cls.wanted_viewer = make_user("wview", "view_wantedgallery")
        cls.plain = make_user("plain")

        cls.pub_gallery = GalleryFactory.create(title="Public Alpha", provider="panda", public=True)
        cls.priv_gallery = GalleryFactory.create(title="Private Beta", provider="fakku", public=False)
        cls.pub_archive = ArchiveFactory.create(
            title="Public Alpha", gallery=cls.pub_gallery, public=True, crc32="11223344", zipped="galleries/a.zip"
        )
        cls.priv_archive = ArchiveFactory.create(
            title="Private Beta", gallery=cls.priv_gallery, public=False, crc32="55667788", zipped="galleries/b.zip"
        )

    def test_admin_report_watchlist(self):
        pinned = validate_and_save_preset(
            user=self.staff,
            target=SavedFilterPreset.Target.ARCHIVE,
            name="Private Watch",
            filter_params={"non_public": "1"},
            pin_to_report=True,
        )
        now = timezone.now()
        report = build_admin_report(
            ReportOptions(since=now - datetime.timedelta(days=1), until=now, sections=("content",))
        )
        watchlist = report["sections"]["content"]["watchlist"]
        self.assertEqual(len(watchlist), 1)
        self.assertEqual(watchlist[0]["slug"], pinned.slug)
        self.assertEqual(watchlist[0]["count"], 1)
        self.assertIn(f"preset={pinned.slug}", watchlist[0]["url"])

        self.client.force_login(self.staff)
        res = self.client.get(reverse("viewer:admin-report"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "Smart View Watchlist")
        self.assertContains(res, "Private Watch")

    def test_search_rss_and_reader_api_presets(self):
        pub_preset = validate_and_save_preset(
            user=self.staff,
            target=SavedFilterPreset.Target.ARCHIVE,
            name="Panda Public",
            filter_params={"provider": "panda"},
            is_public=True,
        )
        priv_preset = validate_and_save_preset(
            user=self.staff,
            target=SavedFilterPreset.Target.ARCHIVE,
            name="Private Only",
            filter_params={"non_public": "1"},
            is_shared=False,
        )

        # Anonymous can use public preset on Search and RSS. The reader API (the image viewer's) needs a login.
        search_res = self.client.get(reverse("viewer:archive-search"), {"preset": pub_preset.slug, "json": "1"})
        self.assertEqual([a["id"] for a in json.loads(search_res.content)["archives"]], [self.pub_archive.pk])

        rss_res = self.client.get(reverse("viewer:archive-rss"), {"preset": pub_preset.slug})
        self.assertEqual(rss_res.status_code, 200)
        self.assertContains(rss_res, "Panda Public")
        self.assertContains(rss_res, "Public Alpha")
        self.assertNotContains(rss_res, "Private Beta")

        api_res = self.client.get(reverse("viewer:api-v1"), {"archives-browse": "", "preset": pub_preset.slug})
        self.assertEqual(api_res.status_code, 401)

        # Anonymous cannot use private preset (falls back cleanly to public archives only)
        anon_priv_res = self.client.get(reverse("viewer:archive-search"), {"preset": priv_preset.slug, "json": "1"})
        self.assertEqual([a["id"] for a in json.loads(anon_priv_res.content)["archives"]], [self.pub_archive.pk])

        # Staff can use private preset on RSS and Search, and presets on the reader API
        self.client.force_login(self.staff)
        api_res = self.client.get(reverse("viewer:api-v1"), {"archives-browse": "", "preset": pub_preset.slug})
        self.assertEqual(api_res.status_code, 200)
        self.assertEqual([a["id"] for a in api_res.json()["objects"]], [self.pub_archive.pk])
        staff_rss = self.client.get(reverse("viewer:archive-rss"), {"preset": priv_preset.slug})
        self.assertContains(staff_rss, "Private Beta")
        self.assertNotContains(staff_rss, "Public Alpha")

        # Favorites preset on RSS for authenticated user
        UserArchivePrefs.objects.create(user=self.staff, archive=self.pub_archive, favorite_group=1)
        fav_preset = validate_and_save_preset(
            user=self.staff,
            target=SavedFilterPreset.Target.ARCHIVE,
            name="My Favs",
            filter_params={"only_favorites": "1"},
        )
        fav_rss = self.client.get(reverse("viewer:archive-rss"), {"preset": fav_preset.slug})
        self.assertContains(fav_rss, "Public Alpha")
        self.assertNotContains(fav_rss, "Private Beta")

    @patch("viewer.services.cold_storage.get_client")
    @patch("viewer.services.cold_storage.ColdStorageService.offload")
    def test_cold_storage_cli_preset(self, mock_offload, mock_get_client):
        mock_get_client.return_value = MagicMock()
        mock_offload.side_effect = lambda archive, **kwargs: MagicMock(
            skipped=False,
            archive_id=archive.pk,
            old_name=archive.zipped.name,
            new_name="galleries/cold/" + archive.zipped.name,
            size=1024,
            message="ok",
        )
        preset = validate_and_save_preset(
            user=self.staff,
            target=SavedFilterPreset.Target.ARCHIVE,
            name="Cold Private",
            filter_params={"non_public": "1"},
        )
        out = io.StringIO()
        call_command("archive_cold_storage", "offload", "--preset", preset.slug, "--dry-run", stdout=out)
        self.assertIn("1 archives match.", out.getvalue())
        self.assertEqual(mock_offload.call_count, 1)
        self.assertEqual(mock_offload.call_args.args[0].pk, self.priv_archive.pk)

        with self.assertRaises(CommandError):
            call_command("archive_cold_storage", "offload", "--preset", "does-not-exist", "--dry-run")

    def test_gallery_wanted_and_stats_presets(self):
        # Gallery preset on manage_galleries, gallery_picker, and stats_api
        g_preset = validate_and_save_preset(
            user=self.gallery_manager,
            target=SavedFilterPreset.Target.GALLERY,
            name="Panda Galleries",
            filter_params={"provider": "panda"},
            is_shared=True,
        )
        self.client.force_login(self.gallery_manager)
        mg_res = self.client.get(reverse("viewer:manage-galleries"), {"preset": g_preset.slug})
        self.assertEqual(mg_res.status_code, 200)
        self.assertContains(mg_res, "Public Alpha")
        self.assertNotContains(mg_res, "Private Beta")

        gp_res = self.client.get(reverse("viewer:api-gallery-picker"), {"preset": g_preset.slug})
        self.assertEqual(gp_res.status_code, 200)
        gp_data = gp_res.json()
        self.assertEqual([g["id"] for g in gp_data["results"]], [self.pub_gallery.pk])
        self.assertEqual(gp_data["active_preset"]["slug"], g_preset.slug)

        stats_page = self.client.get(reverse("viewer:stats-visualizations"))
        self.assertEqual(stats_page.status_code, 200)
        self.assertContains(stats_page, "Panda Galleries")

        stats_res = self.client.get(
            reverse("viewer:api-stats"), {"chart": "timeline", "preset": g_preset.slug}
        )
        self.assertEqual(stats_res.status_code, 200)
        self.assertIn("timeline", stats_res.json())

        # Wanted gallery preset
        w1 = WantedGallery.objects.create(title="Find Me", search_title="Find Me", should_search=True, found=False)
        w2 = WantedGallery.objects.create(title="Already Found", search_title="Already Found", should_search=False, found=True)
        w_preset = validate_and_save_preset(
            user=self.wanted_viewer,
            target=SavedFilterPreset.Target.WANTED,
            name="Active Unfound",
            filter_params={"wanted-should-search": "1", "wanted-not-found": "1"},
            is_shared=True,
        )
        self.client.force_login(self.wanted_viewer)
        w_res = self.client.get(reverse("viewer:wanted-galleries"), {"preset": w_preset.slug})
        self.assertEqual(w_res.status_code, 200)
        self.assertContains(w_res, w1.title)
        self.assertNotContains(w_res, w2.title)
